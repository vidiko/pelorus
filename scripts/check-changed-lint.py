#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Lint committed changes: cppcheck deltas, Ruff format, and function docstrings (ADR-0258).

Usage:
    python3 -I scripts/check-changed-lint.py [--base REF] [--head REF] [--jobs N]
    python3 -I scripts/check-changed-lint.py --self-test
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import io
import os
from pathlib import Path
import re
import shutil
import subprocess  # nosec B404 - explicit argv, no shell, bounded tool calls
import sys
import tarfile
import tempfile

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from tracked_python import (  # noqa: E402
    _git_executable,
    _run_git,
    is_python,
    repo_discovery_env,
)


@dataclass(frozen=True)
class Repository:
    """A repository and its explicit discovery environment."""

    root: Path
    env: dict[str, str]

    def git(self, *args: str) -> bytes:
        """Reuse the shared Git runner and its deadline."""
        return _run_git(
            [_git_executable(), "-C", str(self.root), *args], env=self.env
        ).stdout


def run_tool(
    argv: list[str], root: Path, timeout: int = 60
) -> subprocess.CompletedProcess[str]:
    """Capture a bounded tool invocation; callers interpret its status."""
    return subprocess.run(  # nosec B603 - resolved tool, list argv, no shell, explicit deadline  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit - resolved argv, no shell, explicit deadline
        argv,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args - argv[0] is the cppcheck or Ruff the operator names (--cppcheck, RUFF, PYTHON_LINT_ENV), resolved by shutil.which to an absolute executable; the rest are fixed flags and committed paths; list argv, no shell, explicit deadline
        cwd=root,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def ruff_path() -> str:
    """Mirror the shell lint entry point, including Windows virtualenvs."""
    if os.environ.get("RUFF"):
        return os.environ["RUFF"]
    directory = os.environ.get("PYTHON_LINT_BIN")
    if not directory and os.environ.get("PYTHON_LINT_ENV"):
        venv = Path(os.environ["PYTHON_LINT_ENV"])
        layout = "bin"
        if (venv / "Scripts").is_dir() and not (venv / "bin").is_dir():
            layout = "Scripts"
        directory = str(venv / layout)
    return str(Path(directory) / "ruff") if directory else "ruff"


def resolve_tools(root: Path, cppcheck: str) -> tuple[str, str, str]:
    """Resolve both tools, print versions once, and refuse missing tools."""
    candidates = (
        (cppcheck, "apt install cppcheck"),
        (ruff_path(), "make python-lint"),
    )
    resolved, versions = [], []
    for candidate, fix in candidates:
        executable = shutil.which(candidate)
        if executable is None:
            raise RuntimeError(f"{candidate} not found; fix: {fix}")
        proc = run_tool([executable, "--version"], root)
        if proc.returncode or not proc.stdout.strip():
            raise RuntimeError(f"{candidate} --version failed: {proc.stderr.strip()}")
        resolved.append(str(Path(executable).resolve()))
        versions.append(proc.stdout.strip().splitlines()[0])
        print(versions[-1])
    return resolved[0], resolved[1], versions[0].removeprefix("Cppcheck ")


def revisions(repo: Repository, base: str, head: str) -> tuple[str, str]:
    """Resolve commits before diffing; give an actionable missing-base error."""
    try:
        base_sha = repo.git("rev-parse", "--verify", f"{base}^0").decode().strip()
    except RuntimeError as exc:
        raise RuntimeError(f"base {base} not found; git fetch origin: {exc}") from exc
    head_sha = repo.git("rev-parse", "--verify", f"{head}^0").decode().strip()
    return repo.git("merge-base", base_sha, head_sha).decode().strip(), head_sha


def extract_tree(repo: Repository, rev: str, dest: Path) -> None:
    """Read committed content only, with tar's data extraction filter."""
    raw = repo.git("archive", "--format=tar", rev)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        archive.extractall(dest, filter="data")


def changed_paths(repo: Repository, base: str, head: str) -> list[tuple[str, str, str]]:
    """Return (status, old_path, path) entries, preserving NUL-delimited names."""
    parts = repo.git("diff", "--name-status", "-z", "-M", base, head)
    fields = parts.decode("utf-8", "surrogateescape").split("\0")[:-1]
    entries: list[tuple[str, str, str]] = []
    index = 0
    for _ in range(len(fields)):
        if index >= len(fields):
            break
        status = fields[index]
        if status.startswith(("R", "C")):
            entries.append((status, fields[index + 1], fields[index + 2]))
            index += 3
        else:
            path = fields[index + 1]
            entries.append((status, path, path))
            index += 2
    return entries


def diff_hunks(
    repo: Repository,
    base: str,
    head: str,
    path: str,
    old_path: str | None = None,
) -> Iterator[tuple[int, int, int]]:
    """Yield (new_start, new_count, deleted_indent) for every unified diff hunk.

    deleted_indent is the indentation of the first non-blank deleted line, or -1.
    """
    target = (
        [f"{base}:{old_path}", f"{head}:{path}"]
        if old_path is not None and old_path != path
        else ["--no-renames", base, head, "--", path]
    )
    diff = repo.git("diff", "-U0", *target)
    hunk = rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@.*\n((?:-.*\n)*)"
    for match in re.finditer(hunk, diff, re.M):
        deleted = [line[1:] for line in match[3].splitlines() if line[1:].strip()]
        indent = len(deleted[0]) - len(deleted[0].lstrip()) if deleted else -1
        yield int(match[1]), int(match[2] or b"1"), indent


def ranges(
    repo: Repository,
    base: str,
    head: str,
    path: str,
    old_path: str | None = None,
) -> Iterator[tuple[int, int]]:
    """Yield added line intervals with an exclusive end, ignoring pure deletions."""
    for start, count, _ in diff_hunks(repo, base, head, path, old_path):
        if count:
            yield start, start + count


def format_span(tree: Path, path: str, span: tuple[int, int] | None, ruff: str) -> int:
    """Check one file or interval, preserving Ruff's tool-error distinction."""
    flags = "format --check --no-cache --force-exclude --config".split()
    argv = [ruff, *flags, str(tree / "ruff.toml")]
    if span is not None:
        argv += ["--range", f"{span[0]}-{span[1]}"]
    proc = run_tool([*argv, "--", path], tree)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"ruff format {path}: {proc.stderr.strip()}")
    if proc.returncode == 1:
        location = f":{span[0]}-{span[1] - 1}" if span else ""
        fix = f"--range {span[0]}-{span[1]} " if span else ""
        print(
            f"{path}{location}: changed lines are not ruff-formatted "
            f"(fix: ruff format {fix}{path})"
        )
    return proc.returncode


def ruff_format(
    repo: Repository,
    base: str,
    head: str,
    tree: Path,
    paths: list[tuple[str, str, str]],
    ruff: str,
) -> int:
    """Check added files or changed ranges in existing Python files."""
    files = intervals = unformatted = 0
    for status, old_path, path in paths:
        if Path(path).suffix not in {".py", ".pyi"} or not (tree / path).is_file():
            continue
        files += 1
        spans: list[tuple[int, int] | None] = (
            [None]
            if status in {"A", "C"}
            else list(ranges(repo, base, head, path, old_path))
        )
        for span in spans:
            intervals += int(span is not None)
            unformatted += format_span(tree, path, span, ruff)
    print(
        f"check-changed-lint: ruff format: {files} files, {intervals} ranges, "
        f"{unformatted} unformatted"
    )
    return unformatted


def top_functions(
    tree: ast.Module,
) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Return functions and methods not nested inside another function."""
    found: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    pending: list[ast.AST] = [tree]
    for _ in range(sum(1 for _ in ast.walk(tree))):
        if not pending:
            break
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append(node)
            continue
        pending.extend(reversed(list(ast.iter_child_nodes(node))))
    found.sort(key=lambda item: (item.lineno, item.col_offset))
    return found


def is_overload(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when func carries an @overload or @*.overload decorator."""
    for dec in func.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = (
            target.id
            if isinstance(target, ast.Name)
            else target.attr
            if isinstance(target, ast.Attribute)
            else None
        )
        if name == "overload":
            return True
    return False


def statement_count(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count body statements including nested ones, excluding any docstring node."""
    body = list(func.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return sum(
        1 for stmt in body for node in ast.walk(stmt) if isinstance(node, ast.stmt)
    )


def needs_docstring(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when func is non-exempt and lacks a non-empty docstring."""
    if len(func.name) >= 4 and func.name.startswith("__") and func.name.endswith("__"):
        return False
    if is_overload(func) or statement_count(func) <= 3:
        return False
    doc = ast.get_docstring(func, clean=False)
    return doc is None or not doc.strip()


def function_touched(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    spans: list[tuple[int, int]],
    deletions: list[tuple[int, int]],
) -> bool:
    """Return True when an added range or a deletion touches func's lines.

    A deletion is (line before it, indentation of the deleted text). Directly
    after the last line it counts only when the text was indented as func's body.
    """
    start = min([func.lineno, *(d.lineno for d in func.decorator_list)])
    end = func.end_lineno or func.lineno
    return any(lo <= end and hi > start for lo, hi in spans) or any(
        start <= point < end or (point == end and indent > func.col_offset)
        for point, indent in deletions
    )


def python_docstrings(
    repo: Repository,
    base: str,
    head: str,
    tree: Path,
    paths: list[tuple[str, str, str]],
) -> int:
    """Require docstrings on touched non-exempt Python functions and methods."""
    files = checked = missing = 0
    for _, old_path, path in paths:
        parts = Path(path).parts
        target = tree / path
        if (
            not parts
            or parts[0] == "subprojects"
            or parts[0].startswith("build")
            or not target.is_file()
            or not is_python(target)
        ):
            continue
        files += 1
        try:
            module = ast.parse(target.read_bytes(), filename=path)
        except (SyntaxError, ValueError) as exc:
            line = getattr(exc, "lineno", None) or 1
            raise RuntimeError(f"{path}:{line}: cannot parse Python: {exc}") from exc
        spans = list(ranges(repo, base, head, path, old_path))
        deletions = [
            (start, indent)
            for start, count, indent in diff_hunks(repo, base, head, path, old_path)
            if count == 0
        ]
        for func in top_functions(module):
            if not function_touched(func, spans, deletions):
                continue
            checked += 1
            if needs_docstring(func):
                missing += 1
                print(
                    f"{path}:{func.lineno}: function {func.name} changed without a docstring"
                )
    print(
        f"check-changed-lint: python docstrings: {files} files, "
        f"{checked} functions, {missing} missing"
    )
    return missing


def cppcheck(tree: Path, executable: str, jobs: int) -> list[tuple[str, ...]]:
    """Scan the tree's declared translation units and reject unparsed output."""
    lane = tree / ".config/clang-tidy/lane-files.txt"
    if not lane.is_file():
        return []
    units = [line.split("#", 1)[0].strip() for line in lane.read_text().splitlines()]
    units = [line for line in units if line]
    if not units:
        return []
    file_list = tree.parent / f"{tree.name}-units.txt"
    file_list.write_text("\n".join(units) + "\n", encoding="utf-8")
    flags = "--enable=style --std=c11 --language=c --quiet".split()
    includes = "-I libpelorus/include -I libpelorus/src -I tools".split()
    template = "--template={file}\t{line}\t{id}\t{severity}\t{message}"
    argv = [executable, *flags, "-j", str(jobs), *includes, template]
    argv.append(f"--file-list={file_list}")
    proc = run_tool(argv, tree, 300)
    if proc.returncode:
        raise RuntimeError(f"cppcheck exit {proc.returncode}: {proc.stderr.strip()}")
    return parse_cppcheck(proc.stderr)


def parse_cppcheck(output: str) -> list[tuple[str, ...]]:
    """Refuse any nonempty diagnostic outside the five-field template."""
    findings = []
    for line in output.splitlines():
        if not line:
            continue
        fields = tuple(line.split("\t"))
        if len(fields) != 5 or not fields[1].isdigit():
            raise RuntimeError(f"cppcheck unexpected output: {line}")
        findings.append(fields)
    return findings


def finding_key(tree: Path, finding: tuple[str, ...]) -> tuple[str, str, str]:
    """Source text survives line moves; counts still distinguish duplicates."""
    path, number, ident, _, _ = finding
    source = tree / path
    lines = []
    if source.is_file():
        lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
    index = int(number) - 1
    text = " ".join(lines[index].split()) if 0 <= index < len(lines) else ""
    return path, ident, text


def cppcheck_delta(repo, base, headtree, scratch, tool, jobs, version) -> int:
    """Compare finding multisets, reporting only new occurrences."""
    basetree = scratch / "base"
    extract_tree(repo, base, basetree)
    before = cppcheck(basetree, tool, jobs)
    after = cppcheck(headtree, tool, jobs)
    new = Counter(finding_key(headtree, item) for item in after)
    new.subtract(Counter(finding_key(basetree, item) for item in before))
    count = sum(max(0, value) for value in new.values())
    for item in after:
        key = finding_key(headtree, item)
        if new[key] > 0:
            path, line, ident, severity, message = item
            print(f"{path}:{line}: {severity} {ident}: {message}")
            new[key] -= 1
    print(
        f"check-changed-lint: cppcheck {version}: base {len(before)}, "
        f"head {len(after)}, new {count}"
    )
    return count


def check(
    repo: Repository,
    base: str,
    head: str,
    jobs: int,
    tools: tuple[str, str, str],
) -> int:
    """Return 0 clean, 1 findings, 2 tool/Git/input failure, without tracebacks."""
    try:
        base, head = revisions(repo, base, head)
        paths = changed_paths(repo, base, head)
        with tempfile.TemporaryDirectory(prefix="changed-lint-") as directory:
            scratch = Path(directory)
            tree = scratch / "head"
            extract_tree(repo, head, tree)
            findings = ruff_format(repo, base, head, tree, paths, tools[1])
            findings += python_docstrings(repo, base, head, tree, paths)
            needs_c = any(
                Path(path).suffix in {".c", ".h"}
                or Path(old_path).suffix in {".c", ".h"}
                or path == ".config/clang-tidy/lane-files.txt"
                for _, old_path, path in paths
            )
            if needs_c:
                findings += cppcheck_delta(
                    repo, base, tree, scratch, tools[0], jobs, tools[2]
                )
            else:
                print("cppcheck: no C change, skipped")
        return int(findings > 0)
    except (
        RuntimeError,
        OSError,
        ValueError,
        tarfile.TarError,
        subprocess.TimeoutExpired,
    ) as exc:
        print(f"check-changed-lint: {exc}", file=sys.stderr)
        return 2


def fixture_env() -> dict[str, str]:
    """Strip every inherited Git variable; isolate fixture config and identity."""
    env = {
        key: value
        for key, value in repo_discovery_env().items()
        if not key.startswith("GIT_")
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Self Test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="Self Test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        GIT_AUTHOR_DATE="2026-11-14T00:00:00+0000",
        GIT_COMMITTER_DATE="2026-11-14T00:00:00+0000",
    )
    return env


def fixture_commit(repo: Repository, files: dict[str, str | None]) -> str:
    """Commit fixture files (None deletes) with signing disabled for that run."""
    for name, text in files.items():
        path = repo.root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    repo.git("add", "-A")
    repo.git("-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
    return repo.git("rev-parse", "HEAD").decode().strip()


def fixture_files(root: Path) -> dict[str, str]:
    """Include old lint debt so fixtures detect accidental whole-tree checks."""
    return {
        ".config/clang-tidy/lane-files.txt": "src/a.c\nsrc/b.c\n",
        "src/a.c": "int planted(void)\n{\n    return 0;\n}\n",
        "src/b.c": (
            "int existing(void)\n{\n    int unused = 0;\n"
            "    unused = 1;\n    return 0;\n}\n"
        ),
        "pkg/old.py": "X =(1,2)\nZ = 1\n\n\ndef f():\n    return 1\n",
        "pkg/undoc.py": (
            "def untouched_legacy(x: int) -> int:\n"
            "    a = x + 1\n"
            "    b = a + 2\n"
            "    c = b + 3\n"
            "    return c\n\n\n"
            "def target_undoc(x: int) -> int:\n"
            "    a = x + 1\n"
            "    b = a + 2\n"
            "    c = b + 3\n"
            "    d = c + 4\n"
            "    return d\n\n\n"
            "def documented_fn(x: int) -> int:\n"
            '    """Compute documented sum."""\n'
            "    a = x + 1\n"
            "    b = a + 2\n"
            "    c = b + 3\n"
            "    return c\n"
        ),
        "ruff.toml": (root / "ruff.toml").read_text(),
    }


CLEAN_DOCSTRING_FIXTURE = '''\
from typing import overload


@overload
def pick(value: int) -> int:
    a = value + 1
    b = a + 2
    c = b + 3
    return c


def pick(value: int | str) -> int | str:
    """Return value while exercising nested and exempt shapes."""

    def nested_helper(item: int) -> int:
        first = item + 1
        second = first + 2
        third = second + 3
        return third

    if isinstance(value, int):
        return nested_helper(value)
    return value


def short_branch(flag: bool) -> int:
    if flag:
        return 1
    return 0


class Box:
    def __init__(self, value: int) -> None:
        self.a = value
        self.b = value + 1
        self.c = value + 2
        self.d = value + 3

    def total(self) -> int:
        """Sum the four stored fields."""
        first = self.a + self.b
        second = self.c + self.d
        combined = first + second
        return combined
'''

BAD_METHOD_FIXTURE = """\
class Worker:
    def compute(self, value: int) -> int:
        if value > 0:
            step = value + 1
            return step
        return 0
"""


BODY_FIXTURE = """\
def plain(x: int) -> int:
    a = x + 1
    b = a + 2
    c = b + 3
    return c
"""


def docstring_edge_cases(
    undoc: str,
) -> Iterator[tuple[str, dict[str, str | None], int, str, str]]:
    """Planted cases for blank docstrings, decorators, async and vendored code."""
    blank = BODY_FIXTURE.replace("    a =", '    """ """\n    a =')
    async_body = "async " + BODY_FIXTURE
    decorated = undoc.replace("def target_undoc", "@print\ndef target_undoc")
    three = blank.replace("    c = b + 3\n    return c\n", "    return b\n")
    found = "function plain changed without a docstring"
    yield "p planted blank docstring", {"pkg/p.py": blank}, 1, found, ""
    yield "q planted async function", {"pkg/q.py": async_body}, 1, found, ""
    yield (
        "r planted new decorator",
        {"pkg/undoc.py": decorated},
        1,
        "pkg/undoc.py:9: function target_undoc changed without a docstring",
        "untouched_legacy",
    )
    yield "s three statements after a docstring", {"pkg/s.py": three}, 0, "", ""
    yield "t vendored function", {"subprojects/t.py": BODY_FIXTURE}, 0, "", ""


def docstring_fixture_cases(
    undoc: str,
) -> Iterator[tuple[str, dict[str, str | None], int, str, str]]:
    """Planted bad and clean changed-function docstring cases."""
    touched_undoc = undoc.replace(
        "def target_undoc(x: int) -> int:\n    a = x + 1",
        "def target_undoc(x: int) -> int:\n    a = x + 10",
    )
    yield (
        "i planted changed function without docstring",
        {"pkg/undoc.py": touched_undoc},
        1,
        "pkg/undoc.py:8: function target_undoc changed without a docstring",
        "untouched_legacy",
    )
    yield (
        "j clean function docstrings and exemptions",
        {"pkg/documented.py": CLEAN_DOCSTRING_FIXTURE},
        0,
        "",
        "",
    )
    yield (
        "k planted method nested statements without docstring",
        {"pkg/method_bad.py": BAD_METHOD_FIXTURE},
        1,
        "pkg/method_bad.py:2: function compute changed without a docstring",
        "",
    )
    yield (
        "l renamed Python file without content change",
        {"pkg/undoc.py": None, "pkg/renamed_undoc.py": undoc},
        0,
        "",
        "",
    )
    yield from deleted_line_fixture_cases(undoc)
    yield from docstring_edge_cases(undoc)


def deleted_line_fixture_cases(
    undoc: str,
) -> Iterator[tuple[str, dict[str, str | None], int, str, str]]:
    """Planted cases whose change only deletes lines."""
    dropped_doc = undoc.replace('    """Compute documented sum."""\n', "")
    yield (
        "m planted deleted docstring",
        {"pkg/undoc.py": dropped_doc},
        1,
        "pkg/undoc.py:16: function documented_fn changed without a docstring",
        "untouched_legacy",
    )
    target = undoc.index("def target_undoc")
    yield (
        "n planted deleted last statement",
        {
            "pkg/undoc.py": undoc[:target]
            + undoc[target:].replace("    return d\n", "", 1)
        },
        1,
        "pkg/undoc.py:8: function target_undoc changed without a docstring",
        "untouched_legacy",
    )
    yield (
        "o deleted function after an undocumented one",
        {"pkg/undoc.py": undoc[: undoc.index("\n\ndef documented_fn")]},
        0,
        "",
        "",
    )


def fixture_cases(
    initial: dict[str, str],
) -> Iterator[tuple[str, dict[str, str | None], int, str, str]]:
    """Each case changes a fresh copy of the same baseline."""
    clean, unused, old, undoc = (
        initial[p] for p in ("src/a.c", "src/b.c", "pkg/old.py", "pkg/undoc.py")
    )
    edits: dict[str, str | None] = {
        "src/a.c": clean.replace("0", "1"),
        "pkg/old.py": old.replace("return 1", "return 2"),
    }
    yield "a clean C and Python", edits, 0, "", ""
    yield "b planted unreadVariable", {"src/a.c": unused}, 1, "unreadVariable", ""
    yield "c planted Python", {"pkg/new.py": "Y =(1,2)\n"}, 1, "pkg/new.py", ""
    yield "d adjacent Python", {"pkg/old.py": old.replace("Z = 1", "Z = 2")}, 0, "", ""
    modified: dict[str, str | None] = {"pkg/old.py": old.replace("Z = 1", "Z =(1,2)")}
    yield "e modified Python range", modified, 1, "pkg/old.py:2-2", ""
    extra = "\nint other(void)\n{\n    return 2;\n}\n"
    yield "f unchanged finding", {"src/b.c": unused + extra}, 0, "", ""
    yield "g moved finding", {"src/b.c": "\n\n" + unused}, 0, "", ""
    yield "h unknown base", {"pkg/new.py": "Y = 2\n"}, 2, "base unknown not found", ""
    yield from docstring_fixture_cases(undoc)


def self_test(root: Path, tools: tuple[str, str, str], jobs: int) -> int:
    """Exercise real tools against independent committed base/head fixtures."""
    initial = fixture_files(root)
    failures = 0
    for name, edits, expected, needle, forbidden in fixture_cases(initial):
        with tempfile.TemporaryDirectory(prefix="changed-lint-test-") as directory:
            repo = Repository(Path(directory), fixture_env())
            repo.git("init", "-q")
            base = fixture_commit(repo, dict(initial))
            head = fixture_commit(repo, edits)
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(output):
                rc = check(
                    repo, "unknown" if expected == 2 else base, head, jobs, tools
                )
            text = output.getvalue()
            bad_hit = bool(forbidden and forbidden in text)
            if rc == expected and needle in text and not bad_hit:
                print(f"ok: {name}")
            else:
                failures += 1
                print(f"FAIL: {name} (rc {rc}, want {expected})\n{text}")
    return int(failures > 0)


def job_count(value: str) -> int:
    """Accept plain decimal digits only; reject unreasonable fan-out as a usage error."""
    if not re.fullmatch(r"[0-9]{1,2}", value):
        raise argparse.ArgumentTypeError("jobs must be decimal digits in 1..32")
    number = int(value)
    if not 1 <= number <= 32:
        raise argparse.ArgumentTypeError("jobs must be in 1..32")
    return number


def main() -> int:
    """Parse the public CLI, resolve tools once, and dispatch the check."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/master")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--jobs", default=4, type=job_count)
    parser.add_argument(
        "--cppcheck",
        default="cppcheck",
        help="cppcheck program name on PATH or path (default: cppcheck)",
    )
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        env = repo_discovery_env()
        repo = Repository(Path.cwd(), env)
        root = Path(repo.git("rev-parse", "--show-toplevel").decode().strip())
        tools = resolve_tools(root, args.cppcheck)
        if args.self_test:
            return self_test(root, tools, args.jobs)
        return check(Repository(root, env), args.base, args.head, args.jobs, tools)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"check-changed-lint: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
