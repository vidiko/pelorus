#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check for hardcoded upstream repository and container registry name literals.

Refuses 'github.com/vmafx/pelorus' and 'ghcr.io/vmafx/pelorus' (case-insensitive)
in tracked files outside documentation and an explicit allow-list, and the bare
'VMAFx/pelorus' in workflows, where github.repository names the running
repository. A workflow that compares the repository or owner name with a typed
name can silently skip jobs after a rename. Read Actions expressions from YAML
scalars. Shell tests use a line match inside parsed run scalars only.
Gate on a setting the job needs instead.

Usage:
    python3 -I scripts/check-repo-name-literals.py
    python3 -I scripts/check-repo-name-literals.py [path ...]
    python3 -I scripts/check-repo-name-literals.py --self-test
"""

from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import string
import subprocess  # nosec B404 - fixed git argv, no shell, explicit deadline
import sys
import tempfile
from collections.abc import Iterator
from typing import NamedTuple

try:
    import yaml
except ImportError:
    yaml = None

YAML_REQUIRED = "check-repo-name-literals: PyYAML is required (install python3-yaml)"

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import tracked_python  # noqa: E402

DESCRIPTION = (
    "Check for hardcoded upstream repository and container registry name literals."
)

FORBIDDEN_LITERALS = (
    "github.com/vmafx/pelorus",
    "ghcr.io/vmafx/pelorus",
)

WORKFLOW_PREFIX = ".github/workflows/"
BARE_REPO = re.compile(r"(?<![\w./-])vmafx/pelorus(?!\w)", re.IGNORECASE)
IDENTITIES = {
    "github.repository",
    "github.repository_owner",
    "github.event.repository.name",
    "github.event.repository.full_name",
    "github.event.repository.owner.login",
    "github.event.pull_request.head.repo.full_name",
    "github.event.pull_request.base.repo.full_name",
}
RENDERERS = {"format", "join", "tojson"}
FUNCTIONS = RENDERERS | {
    "contains",
    "startswith",
    "endswith",
    "fromjson",
    "hashfiles",
    "success",
    "always",
    "cancelled",
    "failure",
    "case",
}
COMPARISONS = {"==", "!=", "<", "<=", ">", ">="}
SEPARATORS = {"&&", "||", ","}


class Token(NamedTuple):
    """Keep scalar offsets through grouping and property lookup."""

    text: str
    offset: int
    derived: int | None = None

    @property
    def identity(self) -> int | None:
        """Track the original identity through calls that can render it."""
        return self.offset if self.text in IDENTITIES else self.derived

    @property
    def context(self) -> bool:
        """Only named paths can be context operands, including after grouping."""
        root = self.text.partition(".")[0]
        return root.isidentifier() and root not in {"true", "false", "null"}


def _span(text: str, start: int, alphabet: str) -> int:
    """Find the end of one run of allowed characters."""
    for pos in range(start, len(text)):
        if text[pos] not in alphabet:
            return pos
    return len(text)


def _number_end(text: str, start: int) -> int:
    """Consume a hexadecimal or signed decimal number with optional exponent."""
    if text.startswith(("0x", "0X"), start):
        end = _span(text, start + 2, string.hexdigits)
        if end == start + 2:
            raise ValueError("missing hexadecimal digits")
        return end
    pos = start + (text[start] == "-")
    for marker in ("", ".", "e"):
        if marker and text[pos : pos + 1].lower() != marker:
            continue
        pos += len(marker)
        if marker == "e" and text.startswith(("+", "-"), pos):
            pos += 1
        end = _span(text, pos, string.digits)
        if end == pos:
            raise ValueError("missing decimal digits")
        pos = end
    return pos


def _string_end(text: str, start: int) -> int:
    """Skip doubled quotes inside a single-quoted Actions string."""
    escaped = False
    for pos in range(start + 1, len(text)):
        if escaped:
            escaped = False
        elif text[pos] == "'":
            if not text.startswith("''", pos):
                return pos + 1
            escaped = True
    raise ValueError("unterminated string")


def _token_end(text: str, start: int) -> int:
    """Recognize one token, leaving quoted operators and delimiters intact."""
    char = text[start]
    if char == "'":
        return _string_end(text, start)
    if char in string.ascii_letters + "_":
        return _span(text, start + 1, string.ascii_letters + string.digits + "_-")
    if char in string.digits + "-":
        return _number_end(text, start)
    if text.startswith(("<=", ">=", "==", "!=", "&&", "||"), start):
        return start + 2
    if char in "()[]!<>.,*":
        return start + 1
    raise ValueError(f"unexpected character {char!r}")


def _expressions(text: str, implicit: bool) -> Iterator[list[Token]]:
    """Read an implicit if condition or each interpolation up to its unquoted close."""
    if not implicit and "${{" not in text:
        return
    wrapped = not implicit or text.lstrip().startswith("${{")
    inside = not wrapped
    tokens = []
    end = 0
    for pos, char in enumerate(text):
        if pos < end or char.isspace():
            continue
        if not inside:
            if text.startswith("${{", pos):
                inside = True
                end = pos + 3
            elif implicit:
                raise ValueError("text outside wrapped condition")
        elif wrapped and text.startswith("}}", pos):
            yield tokens
            tokens = []
            inside = False
            end = pos + 2
        else:
            end = _token_end(text, pos)
            tokens.append(Token(text[pos:end].lower(), pos))
    if inside and wrapped:
        raise ValueError("missing }}")
    if not wrapped:
        yield tokens


def _terms(tokens: list[Token], function: str) -> Iterator[tuple[list[Token], bool]]:
    """Split at logical operators and commas, marking complete call arguments."""
    start = 0
    argument_start = True
    need_operand = True
    for pos, token in enumerate(tokens):
        word = token.text
        if need_operand and word == "!":
            continue
        if word in SEPARATORS or word in COMPARISONS:
            if need_operand or (word == "," and not function):
                raise ValueError(f"unexpected {word}")
            if word in SEPARATORS:
                yield tokens[start:pos], argument_start and word == ","
                argument_start = word == ","
                start = pos + 1
            need_operand = True
        elif not need_operand or word in {"!", "."}:
            raise ValueError(f"unexpected {word}")
        else:
            need_operand = False
    if need_operand:
        raise ValueError("missing operand")
    yield tokens[start:], argument_start


def _context_comparison(term: list[Token]) -> bool:
    """Permit direct equality and inequality between two context paths."""
    return (
        len(term) == 3
        and term[1].text in {"==", "!="}
        and term[0].context
        and term[2].context
    )


def _reduce(tokens: list[Token], function: str, gates: list[int]) -> Token:
    """Preserve grouped values and defer rendered identities until their use."""
    if function and not tokens:
        return Token("", -1)
    derived = None
    for term, argument in _terms(tokens, function):
        if not function and len(tokens) == 1:
            return tokens[0]
        if _context_comparison(term):
            continue
        for token in term:
            offset = token.identity
            if offset is None:
                continue
            if function in RENDERERS and argument and len(term) == 1:
                derived = offset
            else:
                gates.append(offset)
    return Token("", -1, derived)


def _property(parent: list[Token], name: str, gates: list[int]) -> None:
    """Join one property, keeping a dynamic index distinct from a literal path."""
    if not parent:
        raise ValueError("missing property base")
    base = parent.pop()
    if base.identity is not None:
        gates.append(base.identity)
    path = ""
    if base.context and name and "." not in name:
        path = f"{base.text}.{name}"
    parent.append(Token(path, base.offset))


def _close_group(
    stack, current: list[Token], closer: str, gates: list[int]
) -> list[Token]:
    """Reduce a completed group to an operand or a property on its parent."""
    if not stack:
        raise ValueError(f"unexpected {closer}")
    opener, function, parent = stack.pop()
    if (opener, closer) not in {("(", ")"), ("[", "]")}:
        raise ValueError("mismatched delimiters")
    result = _reduce(current, function, gates)
    if closer == "]":
        if result.identity is not None:
            gates.append(result.identity)
        key = result.text
        _property(parent, key[1:-1] if key.startswith("'") else "", gates)
    else:
        parent.append(result)
    return parent


def _gate_offsets(tokens: list[Token], condition: bool) -> list[int]:
    """Reduce groups, calls and indexes inside out with one stack frame per opener."""
    gates = []
    stack = []
    current = []
    for token in tokens:
        word = token.text
        if word in {"(", "["}:
            function = ""
            if word == "(" and current and current[-1].text[:1].isidentifier():
                function = current.pop().text
                if function not in FUNCTIONS:
                    raise ValueError(f"unknown function {function}")
            stack.append((word, function, current))
            current = []
        elif word in {")", "]"}:
            current = _close_group(stack, current, word, gates)
        elif current and current[-1].text == ".":
            current.pop()
            _property(current, word, gates)
        elif word == "*" and not (stack and stack[-1][0] == "["):
            raise ValueError("unexpected wildcard")
        else:
            current.append(token)
    if stack:
        raise ValueError("unclosed delimiter")
    result = _reduce(current, "", gates)
    if condition and result.identity is not None:
        gates.append(result.identity)
    return gates


_SHELL_WORD = r"""(?:"[^"]*"|'[^']*'|[^\s"';&|()]+)"""
_SHELL_TEST = re.compile(
    r"(?:^|[;&|(])\s*(?:(?:if|elif|while|until|!)\s+)*"
    rf"(?:\[\[?|\btest)\s+({_SHELL_WORD})\s+(?:==?|!=)\s+({_SHELL_WORD})(?=\s|$|[;&|)])",
)
_SHELL_IDENTITY = re.compile(
    r"\$(?:GITHUB_REPOSITORY(?:_OWNER)?|\{GITHUB_REPOSITORY(?:_OWNER)?\})"
)


def _shell_offsets(text: str) -> Iterator[int]:
    """Match whole test operands on one run line, in either order."""
    start = 0
    for line in text.splitlines(keepends=True):
        for match in _SHELL_TEST.finditer(line):
            for index in (1, 2):
                context = match[index].strip('"')
                literal = match[3 - index]
                if _SHELL_IDENTITY.fullmatch(context) and "$" not in literal:
                    yield start + match.start(index)
        start += len(line)


def _scalars(root: yaml.Node) -> Iterator[tuple[str, yaml.ScalarNode]]:
    """Expand each collection once, including mapping keys, even with cyclic aliases."""
    stack = [("", root)]
    seen = set()
    # One pop for the root and one per child reference in each distinct collection.
    while stack:
        role, node = stack.pop()
        if isinstance(node, yaml.ScalarNode):
            yield role, node
        elif node not in seen:
            seen.add(node)
            if isinstance(node, yaml.MappingNode):
                for key, value in node.value:
                    stack.append(("", key))
                    name = key.value if isinstance(key, yaml.ScalarNode) else ""
                    stack.append((name, value))
            else:
                stack.extend(("", item) for item in node.value)


def _source_line(node: yaml.ScalarNode, text: str, offset: int) -> int:
    """Map a block token back through YAML folding, which changes only whitespace."""
    first = node.start_mark.line + 1
    if node.style not in {"|", ">"}:
        return first
    # Count from the end so tags, anchors and header comments cannot shift a token.
    remaining = len("".join(node.value[offset:].split()))
    lines = text[node.start_mark.index : node.end_mark.index].splitlines()
    for index in range(len(lines) - 1, 0, -1):
        remaining -= len("".join(lines[index].split()))
        if remaining <= 0:
            return first + index
    return first


if yaml is not None:

    class _WorkflowLoader(yaml.SafeLoader):
        """Read a leading Actions negation as part of an unquoted if value."""

        _if_key = False
        _if_value = False

        def get_token(self):
            """Keep the mapping value role across an optional YAML anchor."""
            token = super().get_token()
            if not isinstance(token, yaml.AnchorToken):
                self._if_value = self._if_key and isinstance(token, yaml.ValueToken)
                self._if_key = (
                    isinstance(token, yaml.ScalarToken) and token.value == "if"
                )
            return token

        def fetch_tag(self):
            """Let the plain scalar scanner consume !expr, preserving !!str tags."""
            if self._if_value and self.peek(1) in string.ascii_letters + "_( ":
                self.fetch_plain()
            else:
                super().fetch_tag()


def _workflow_findings(content: str, path: str) -> list[str]:
    """Parse once and report unreadable input instead of silently skipping a gate."""
    try:
        root = yaml.compose(content, Loader=_WorkflowLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        return [f"{path}:{mark.line + 1 if mark else 1}: unreadable-yaml"]
    if root is None:
        return []
    findings = set()
    for role, node in _scalars(root):
        offsets = list(_shell_offsets(node.value)) if role == "run" else []
        try:
            for tokens in _expressions(node.value, role == "if"):
                offsets.extend(_gate_offsets(tokens, role == "if"))
        except ValueError as exc:
            findings.add((node.start_mark.line + 1, f"unreadable-expression {exc}"))
        for offset in offsets:
            findings.add((_source_line(node, content, offset), "repository-name gate"))
    return [f"{path}:{line}: {message}" for line, message in sorted(findings)]


ALLOWLIST: dict[str, str] = {
    ".devcontainer/Dockerfile.praetor": "generated by another tool; do not touch",
    ".devcontainer/base/Containerfile": "Containerfile comments and default ARG fallback for upstream source repository",
    ".devcontainer/base/licensing.json": "licence provenance of shipped files names the upstream source",
    ".devcontainer/devcontainer.json": "baseImage digest pin consumes upstream image until fork publishes its own",
    ".github/ISSUE_TEMPLATE/config.yml": "static issue template configuration linking upstream documentation",
    "scripts/bench/record.schema.json": "schema $id URL is a stable identifier",
    "scripts/check-repo-name-literals.py": "repo name guard script defining the checked literals",
    "scripts/release/fixtures/expected-release-notes.txt": "release notes fixture strings",
    "scripts/release/release_notes.py": "release notes self-test fixture strings",
    "scripts/release/write-patch-notice.sh": "upstream default fallback when GITHUB_SERVER_URL/GITHUB_REPOSITORY unset",
    "tools/tester/Containerfile": "Containerfile default ARG fallback for upstream source repository",
    "tools/tester/licensing.json": "licence provenance of shipped files names the upstream source",
    "tools/tester/pelorus_tester_fixtures.py": "USER_AGENT identifies the tool upstream",
    "tools/tester/report.schema.json": "schema $id URL is a stable identifier",
}


class GitListError(RuntimeError):
    """git ls-files could not list tracked files."""


def get_tracked_files(repo_root: pathlib.Path, git: str) -> list[pathlib.Path]:
    """Retrieve git-tracked files via git ls-files -z; raise GitListError on failure."""
    try:
        proc = subprocess.run(  # nosec B603 - fixed git argv; list argv, no shell  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit - argv is the resolved git binary plus constants, no shell, explicit deadline
            [git, "ls-files", "-z"],
            cwd=repo_root,
            capture_output=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitListError(f"git ls-files failed: {exc}") from exc
    try:
        names = proc.stdout.decode("utf-8").split("\0")
    except UnicodeDecodeError as exc:
        raise GitListError(f"git ls-files output is not UTF-8: {exc}") from exc
    try:
        return tracked_python.require_files(
            [repo_root / name for name in names if name], "git ls-files"
        )
    except RuntimeError as exc:
        raise GitListError(str(exc)) from exc


def check_file_content(path: pathlib.Path, rel_path: str) -> list[str]:
    """Scan file lines for forbidden literals, returning list of violation strings."""
    violations: list[str] = []
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [f"{rel_path}: could not read: {exc}"]

    is_workflow = rel_path.startswith(WORKFLOW_PREFIX)
    if is_workflow and rel_path.endswith((".yml", ".yaml")):
        violations.extend(_workflow_findings(content, rel_path))
    for line_no, line in enumerate(content.splitlines(), start=1):
        # A regex-escaped form (github\\.com/...) names the same repository.
        line_lower = line.lower().replace("\\.", ".")
        for literal in FORBIDDEN_LITERALS:
            if literal in line_lower:
                violations.append(
                    f"{rel_path}:{line_no}: found forbidden literal '{literal}'"
                )
        if is_workflow and BARE_REPO.search(line):
            violations.append(
                f"{rel_path}:{line_no}: found bare repository name 'VMAFx/pelorus'; use github.repository"
            )
    return violations


def check_paths(
    paths: list[pathlib.Path],
    repo_root: pathlib.Path,
    allowlist: dict[str, str],
    check_stale_allowlist: bool = True,
) -> tuple[list[str], list[str]]:
    """Check files against forbidden literals and validate allowlist entries."""
    violations: list[str] = []
    stale_errors: list[str] = []

    for path in paths:
        try:
            rel = path.relative_to(repo_root).as_posix()
        except ValueError:
            rel = path.as_posix()

        if rel.startswith("docs/") or rel.endswith(".md"):
            continue

        file_violations = check_file_content(path, rel)
        if rel not in allowlist:
            violations.extend(file_violations)

    if check_stale_allowlist:
        for allow_path in sorted(allowlist.keys()):
            full_path = repo_root / allow_path
            if not full_path.is_file():
                stale_errors.append(
                    f"stale allow-list entry: '{allow_path}' does not exist on disk"
                )
                continue
            has_literal = False
            try:
                content = full_path.read_text(encoding="utf-8", errors="replace")
                content_lower = content.lower()
                for literal in FORBIDDEN_LITERALS:
                    if literal in content_lower:
                        has_literal = True
                        break
            except OSError:
                has_literal = False

            if not has_literal:
                stale_errors.append(
                    f"stale allow-list entry: '{allow_path}' contains none of the forbidden literals"
                )

    return violations, stale_errors


# (label, files {path: text}, allow-list, check stale entries, expected finding or None)
_SELF_CASES: tuple[
    tuple[str, dict[str, str], dict[str, str], bool, str | None], ...
] = (
    (
        "workflow literal",
        {
            ".github/workflows/publish.yml": "name: Test\nenv:\n  IMAGE: ghcr.io/vmafx/pelorus\n"
        },
        {},
        False,
        ".github/workflows/publish.yml:3: found forbidden literal 'ghcr.io/vmafx/pelorus'",
    ),
    (
        "allow-listed file",
        {"tools/allowed.py": 'REPO = "https://github.com/vmafx/pelorus"\n'},
        {"tools/allowed.py": "valid allowlist entry"},
        True,
        None,
    ),
    (
        "stale allow-list entry",
        {"tools/clean.py": 'MSG = "clean content"\n'},
        {"tools/clean.py": "stale allowlist reason"},
        True,
        "stale allow-list entry: 'tools/clean.py' contains none of the forbidden literals",
    ),
    (
        "docs and markdown",
        {
            "docs/readme.txt": "See https://github.com/VMAFx/pelorus\n",
            "NOTES.md": "Image is ghcr.io/vmafx/pelorus\n",
        },
        {},
        False,
        None,
    ),
    (
        "bare name in workflow",
        {
            ".github/workflows/verify.yml": "run: gh attestation verify x -R VMAFx/pelorus\n"
        },
        {},
        False,
        ".github/workflows/verify.yml:1: found bare repository name 'VMAFx/pelorus'",
    ),
    (
        "regex-escaped literal",
        {
            ".github/workflows/sign.yml": "--certificate-identity-regexp '^https://github\\.com/VMAFx/pelorus/'\n"
        },
        {},
        False,
        ".github/workflows/sign.yml:1: found forbidden literal 'github.com/vmafx/pelorus'",
    ),
)


_GATE_CASES = (
    ("negated group", "if: !(github.repository == 'a/b')", 1),
    ("negated function", "if: !contains(github.repository, 'a/b')", 1),
    ("negated identity", "if: !github.repository", 1),
    (
        "computed JSON list",
        """if: contains(fromJSON('["a/b"]'), github.repository)""",
        1,
    ),
    ("computed format literal", "if: github.repository == format('{0}/b', 'a')", 1),
    ("compared JSON result", """if: toJSON(github.repository) == '"a/b"'""", 1),
    ("compared format result", "if: format('{0}', github.repository) != ''", 1),
    ("function result", "if: github.repository == format('{0}', 'x/y')", 1),
    ("negated context", "if: (!github.repository) == 'x/y'", 1),
    ("string property", "if: github.repository == 'x/y'.length", 1),
    ("nested call", "if: contains(format('{0}', github.repository), 'x')", 1),
    ("ordered contexts", "if: github.repository <= vars.EXPECTED", 1),
    ("boolean literal", "if: false != github.repository", 1),
    ("logical operand", "if: success() && github.repository", 1),
    ("identity as key", "if: vars[github.repository] == 'ok'", 1),
    ("tested join", "if: endsWith(join(github.repository, '/'), vars.NAME)", 1),
    ("other function", 'env: {R: "${{ hashFiles(github.repository) }}"}', 1),
    ("chained equality", "if: github.repository == 'x/y' == true", 1),
    (
        "anchored flow",
        """steps: [{if: &gate !!str "github['repository'] == 'x/y'"}]""",
        1,
    ),
    (
        "folded interpolation",
        "with:\n  name: >- # github.repository\n    github.repository\n    ${{ 'x/y' ==\n    (github['repository']) }}",
        5,
    ),
    ("grouped owner", "if: contains(('vidiko'), ((github)['repository_owner']))", 1),
    (
        "shell condition",
        'run: |\n  if [ "${GITHUB_REPOSITORY}" != x/y ]; then exit 0; fi',
        2,
    ),
    ("upstream-name gate", "if: github.repository == 'VMAFx/pelorus'", 1),
    ("renamed-repository gate", "if: ${{ github.repository != 'vidiko/pelorus' }}", 1),
    ("reversed operands", "if: ${{ 'VMAFx/pelorus' == github.repository }}", 1),
    ("index syntax", "if: github['repository'] == 'vidiko/pelorus'", 1),
    ("YAML doubled quotes", "if: 'github[''repository''] == ''x/y'''", 1),
    ("grouped operands", "if: ((github.repository)) == ('x/y')", 1),
    ("folded expression", "if: >-\n  github.repository\n  == 'x/y'", 2),
    ("literal block", "if: |\n  success() &&\n  'x/y' !=\n  github.repository", 4),
    ("owner gate", "if: github.repository_owner == 'vidiko'", 1),
    ("event repository", "if: github.event.repository.full_name == 'x/y'", 1),
    ("repository name", "if: contains('x', github.event.repository.name)", 1),
    ("owner login", "if: endsWith(github.event['repository'].owner.login, 'x')", 1),
    ("string function", "if: startsWith(github.repository_owner, 'vidiko')", 1),
    (
        "head repository",
        "if: github.event.pull_request.head.repo.full_name == 'x/y'",
        1,
    ),
    (
        "base repository",
        "if: github.event.pull_request.base.repo.full_name != 'x/y'",
        1,
    ),
    (
        "embedded gate",
        "steps:\n  - env:\n      OK: prefix ${{ github.repository == 'x/y' }}",
        3,
    ),
    (
        "quoted delimiter",
        "env:\n  OK: ${{ 'it''s }}' }} ${{ github.repository != 'x/y' }}",
        2,
    ),
    ("shell test", 'run: |\n  [ "$GITHUB_REPOSITORY" = "vidiko/pelorus" ]', 2),
    ("bare shell literal", 'run: test "$GITHUB_REPOSITORY" = vidiko/pelorus', 1),
    ("reversed shell", 'run: |\n  [[ "vidiko" != "${GITHUB_REPOSITORY_OWNER}" ]]', 2),
)

_ALLOWED_CASES = (
    ("bare interpolation", 'env: {R: "${{ github.repository }}"}'),
    ("format argument", "env: {R: \"${{ format('repo {0}', github.repository) }}\"}"),
    ("nested render", 'env: {R: "${{ toJSON(join(github.repository)) }}"}'),
    ("negated setting", "if: !vars.DISABLED"),
    ("negated call", "if: !cancelled()"),
    ("negated comparison", "if: !(github.repository != vars.EXPECTED)"),
    ("logical comparison", "if: success() && github.repository == vars.EXPECTED"),
    ("separate shell lines", 'run: |\n  test "$GITHUB_REPOSITORY" =\n  echo ok'),
    ("dynamic index", "if: github[vars.FIELD] == 'x/y'"),
    ("index with dot", "if: github['event.repository.name'] == 'x/y'"),
    (
        "context comparison",
        "if: github.event.pull_request.head.repo.full_name == github.repository",
    ),
    ("setting gate", "if: vars.RELEASE_BOT_CLIENT_ID != ''"),
    ("event gate", "if: github.event_name == 'schedule'"),
    ("YAML setting", "if: 'github[''repository''] == vars.EXPECTED'"),
    ("owner id", "if: github.repository_owner_id == '123'"),
    (
        "default branch",
        "if: github.ref == format('refs/heads/{0}', github.event.repository.default_branch)",
    ),
    ("comment", "# github.repository == 'x/y'\nname: build"),
    ("quoted expression text", "if: contains('github.repository == ''x/y''', 'x')"),
    ("shell variable", 'run: |\n  [ "$GITHUB_REPOSITORY" = "$EXPECTED_REPOSITORY" ]'),
    (
        "shell expansions",
        'run: |\n  [ "$GITHUB_REPOSITORY" = ${EXPECTED_REPOSITORY} ]\n'
        '  [ "$GITHUB_REPOSITORY" = "$(expected_repo)" ]\n  [ "$GITHUB_REPOSITORY" = vidiko/$PROJECT ]',
    ),
    ("outside run", 'name: test "$GITHUB_REPOSITORY" = vidiko/pelorus'),
    (
        "operators",
        "if: case(!false && 0xff >= -1.2e+3, true, null) || contains(matrix.*.os, 'linux')",
    ),
    ("alias cycle", "steps: &steps [*steps]"),
)


def _workflow_cases():
    """Exercise the parsed workflow path and require the specific diagnostic and line."""
    path = ".github/workflows/render.yaml"
    for label, body, line in _GATE_CASES:
        yield label, {path: body}, {}, False, f"{path}:{line}: repository-name gate"
    for label, body in _ALLOWED_CASES:
        yield label, {path: body}, {}, False, None
    for label, body, reason in (
        ("unknown function", "if: foo(github.repository)", "unreadable-expression"),
        ("bad grouping", "if: (github.repository]", "unreadable-expression"),
        ("dangling negation", 'if: "!"', "unreadable-expression"),
        ("missing operand", "if: github.repository ==", "unreadable-expression"),
        (
            "unterminated string",
            "if: github.repository == 'x/y",
            "unreadable-expression",
        ),
        ("stray character", "if: github.repository @ 'x/y'", "unreadable-expression"),
        (
            "missing delimiter",
            'env: {OK: "${{ github.repository"}',
            "unreadable-expression",
        ),
        ("malformed YAML", "jobs: [}", "unreadable-yaml"),
    ):
        yield label, {path: body}, {}, False, f"{path}:1: {reason}"


def _run_case(
    tmp_dir: pathlib.Path,
    case: tuple[str, dict[str, str], dict[str, str], bool, str | None],
) -> str | None:
    """Plant one case in its own tree; return a failure text or None."""
    label, files, allowlist, stale, expected = case
    root = tmp_dir / label.replace(" ", "-")
    paths: list[pathlib.Path] = []
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        paths.append(path)
    violations, stale_errors = check_paths(
        paths, root, allowlist, check_stale_allowlist=stale
    )
    found = violations + stale_errors
    if expected is None:
        return f"{label}: refused: {found}" if found else None
    if not any(expected in item for item in found):
        return f"{label}: expected {expected!r}, got {found}"
    print(f"planted case '{label}' failing output:")
    for item in found:
        print(f"  {item}")
    return None


def run_self_test() -> int:
    """Run the planted cases: violations, allow-list, stale entry, docs, bare workflow name."""
    if yaml is None:
        print(YAML_REQUIRED, file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp_dir_str:
        failures = []
        for case in (*_SELF_CASES, *_workflow_cases()):
            failure = _run_case(pathlib.Path(tmp_dir_str), case)
            if failure:
                failures.append(failure)
        if failures:
            for failure in failures:
                print(f"self-test FAIL: {failure}", file=sys.stderr)
            return 1
    print("check-repo-name-literals self-test: ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Check selected paths or the tracked tree, or run the planted cases."""
    if yaml is None:
        print(YAML_REQUIRED, file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run self-test on planted cases",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=pathlib.Path,
        help="Optional files to check (defaults to git-tracked files)",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    repo_root = pathlib.Path(__file__).resolve().parent.parent

    if args.paths:
        files = [p.resolve() for p in args.paths]
        check_stale = False
    else:
        git = shutil.which("git")
        if git is None or not pathlib.Path(git).is_file():
            print(
                "check-repo-name-literals: git not on PATH; pass files or use --self-test",
                file=sys.stderr,
            )
            return 2
        try:
            files = get_tracked_files(repo_root, git)
        except GitListError as exc:
            print(f"check-repo-name-literals: {exc}", file=sys.stderr)
            return 2
        check_stale = True

    violations, stale_errors = check_paths(
        files, repo_root, ALLOWLIST, check_stale_allowlist=check_stale
    )

    if violations or stale_errors:
        for err in violations:
            print(f"check-repo-name-literals: {err}", file=sys.stderr)
        for err in stale_errors:
            print(f"check-repo-name-literals: {err}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
