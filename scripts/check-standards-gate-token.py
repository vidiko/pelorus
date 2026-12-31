#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Refuse a workflow step that runs the standards audit without the job token.

The audit reads a shared Renovate preset over the forge API. Without a token the
read is anonymous, and a runner address over the anonymous limit gets HTTP 403,
which fails the gate for no reason in the change under test.

Findings, for `.github/workflows/*.{yml,yaml}`:
- a step that runs the audit has no `GITHUB_TOKEN` or `GH_TOKEN` in its own
  `env:`. The audit is `standardsctl audit`, `praetorctl audit`, the same through
  `go run`, `engine.sh audit`, `make audit` or `make verify-all`;
- such a token is anything but `${{ github.token }}` or `${{ secrets.GITHUB_TOKEN }}`;
- the job or the workflow of such a step sets one of the two names, which hands
  the token to steps that do not need it;
- no workflow runs the audit at all, so this check would guard nothing.

A name inside a quoted argument is text, except behind `sh -c` and `eval`. An
audit with `--offline` reads no forge, so it needs no token and does not count.

Limits: a call inside a here-document, a script, a composite action or a variable
is not seen, nor is another make target that reaches the audit. `AUDIT_FLAGS` is
read from the make call itself, not from `export` or `env:`. A command that takes
the token away again, such as `unset GITHUB_TOKEN` or `env -i`, is not refused.
YAML that `check-step-outputs.py` does not read fails with `file:line`.

Usage:
    python3 -I scripts/check-standards-gate-token.py
    python3 -I scripts/check-standards-gate-token.py --self-test
"""

from __future__ import annotations

import argparse
import importlib.util
import pathlib
import re
import sys

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
sys.dont_write_bytecode = True

from shell_scan import WORKFLOW_SUFFIXES  # noqa: E402
from step_output_writes import (  # noqa: E402
    Command,
    _quote_step,
    plain_blanks,
    split_assignments,
    split_script,
    stage_parts,
    without_redirects,
)


def _load_step_outputs():
    """Load the workflow parser of check-step-outputs.py by path."""
    path = _SCRIPTS_DIR / "check-step-outputs.py"
    spec = importlib.util.spec_from_file_location("check_step_outputs", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path}: cannot load")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


PARSER = _load_step_outputs()
WORKFLOWS = _SCRIPTS_DIR.parent / ".github" / "workflows"
TOKEN_NAMES = ("GITHUB_TOKEN", "GH_TOKEN")
JOB_TOKEN_RE = re.compile(r"\$\{\{\s*(?:github\.token|secrets\.GITHUB_TOKEN)\s*\}\}")
# The engine or its launcher, without folder and without the `@<ref>` of `go run`.
ENGINE_RE = re.compile(r"(?:standardsctl|praetorctl)(?:\.exe)?|engine\.sh")
# The targets of the Makefile that run the audit.
MAKE_TARGETS = frozenset({"audit", "verify-all"})
MAKES = frozenset({"make", "gmake"})
# `$(command -v X)` and `$(which X)`, also in backticks, name the program X.
LOOKUP_RE = re.compile(r"(?:\$\(|`)\s*(?:command\s+-v|which)\s+([\w./\\-]+)\s*(?:\)|`)")
PRINTERS = frozenset({"echo", "printf"})
SHELLS = frozenset({"sh", "bash", "dash", "zsh"})
SHELL_COMMAND_RE = re.compile(r"-[a-z]*c[a-z]*")
OFFLINE = frozenset({"-offline", "--offline"})
AUDIT_FLAGS_RE = re.compile(
    r"\s*AUDIT_FLAGS\s*(?P<operator>[+:?!]*)=(?P<value>.*)", re.DOTALL
)
# The parts of a shell word: "...", $'...', '...', an escaped character, any other.
PART_RE = re.compile(
    r"""\$?"(?P<double>(?:\\.|[^"\\])*)"|\$'(?P<ansi>(?:\\.|[^'\\])*)'"""
    r"""|'(?P<single>[^']*)'|\\(?P<escaped>.)|(?P<plain>[^\s;|&<>()"'\\])""",
    re.DOTALL,
)
DECODED_WORD_RE = re.compile(
    f"(?:{re.sub('[?]P<[a-z]+>', '?:', PART_RE.pattern)})+", re.DOTALL
)
EXPRESSION_RE = re.compile(r"\$\{\{.*?\}\}")
NO_AUDIT = "no workflow step runs the standards audit; this check guards nothing"


def cut_substitutions(text: str) -> tuple[str, list[str]]:
    """Return shell text with its command substitutions masked, and their scripts.

    The mask keeps the length of the text. A substitution inside another one stays
    in the script of the outer one.
    """
    scripts: list[str] = []
    kept: list[str] = []
    stack: list[str] = []
    i, begin, level = 0, -1, 0
    for _ in range(len(text)):
        if i >= len(text):
            break
        before = len(stack)
        size = _quote_step(text, i, stack)
        if text[i] == "`" and stack[-1:] == ['"'] and len(stack) == before:
            stack.append("`")  # The step reads no backtick inside double quotes.
        opens = text.startswith("$(", i) or text[i] == "`"
        if begin < 0 and opens and len(stack) > before:
            begin, level = i + size, before
            kept.append("X" * size)
        elif begin < 0:
            kept.append(text[i : i + size])
        else:
            kept.append("X" * size)
            if len(stack) <= level:
                scripts.append(text[begin:i])
                begin = -1
        i += size
    return "".join(kept)[: len(text)], scripts


def decode_part(part: re.Match[str]) -> str:
    """Return one part of a shell word as the command receives it."""
    kind, text = str(part.lastgroup), part.group(str(part.lastgroup))
    if kind == "double":
        return re.sub(r'\\([\\"$`])', r"\1", text)
    if kind == "ansi":
        return re.sub(r"\\([\\'\"])", r"\1", text)
    if kind == "escaped" and text.isalnum():
        return "\\" + text  # A Windows path, as `bin\\standardsctl.exe`.
    return text


def decoded_words(text: str) -> list[str]:
    """Split shell text into words, and take one level of quoting off each."""
    return [
        "".join(decode_part(part) for part in PART_RE.finditer(word.group(0)))
        for word in DECODED_WORD_RE.finditer(text)
    ]


def inner_scripts(words: list[str]) -> list[str]:
    """Return the arguments that `sh -c` or `eval` in these words runs as a script."""
    names = [re.split(r"[/\\]", word)[-1] for word in words]
    for at, name in enumerate(names):
        rest = words[at + 1 :]
        if name == "eval":
            return [" ".join(rest)]
        if name in SHELLS and any(SHELL_COMMAND_RE.fullmatch(word) for word in rest):
            return [word for word in rest if len(word.split()) > 1]
    return []


def is_offline(flags: list[str]) -> bool:
    """Tell whether the last offline flag among these switches the forge off.

    The engine takes the last one. One with a value, as `--offline=false`, proves
    nothing here, not even `--offline=true`.
    """
    last = [flag for flag in flags if flag.partition("=")[0] in OFFLINE][-1:]
    return not OFFLINE.isdisjoint(last)


def make_is_offline(words: list[str]) -> bool:
    """Tell whether the AUDIT_FLAGS that make builds from its words are offline.

    `+=` adds to the value, and `?=` keeps one that is set. The environment can set
    one unseen, so `?=` proves nothing, and neither does `!=`, which runs a command.
    """
    flags: list[str] = []
    for match in filter(None, map(AUDIT_FLAGS_RE.fullmatch, words)):
        if match["operator"] == "?":
            continue
        if match["operator"] != "+":
            flags = []
        if match["operator"] != "!":
            flags += match["value"].split()
    return is_offline(flags)


def names_audit(words: list[str], assigned: list[str]) -> bool:
    """Tell whether the words of one command run the audit, behind any wrapper.

    ASSIGNED holds the assignments before the command. Only make reads AUDIT_FLAGS.
    """
    names = [re.split(r"[/\\]", word.split("@")[0])[-1] for word in words]
    for at, name in enumerate(names):
        rest = words[at + 1 :]
        if name in MAKES and MAKE_TARGETS.intersection(rest):
            return not make_is_offline([*assigned, *words])
        if not ENGINE_RE.fullmatch(name) or is_offline(rest):
            continue
        # Global options stand before the subcommand, each with at most one value.
        for before, word in zip(["", *rest], rest):
            if word == "audit":
                return True
            if not word.startswith("-") and not before.startswith("-"):
                break
    return False


def runs_audit(run_text: str) -> bool:
    """Tell whether shell text runs the audit; its name in an argument is no call."""
    queue = [EXPRESSION_RE.sub("X", run_text)]
    # Each inner script is shorter than the text around it, so the queue ends.
    for script in queue:
        for command in split_script(LOOKUP_RE.sub(r"\1", script)):
            for stage in stage_parts(command):
                text, inner = cut_substitutions(stage.text)
                queue.extend(inner)
                masked = Command(text, stage.flat)
                words = decoded_words(without_redirects(masked))
                assigned = split_assignments(masked)[0]
                if "".join(words[:1]) in PRINTERS:
                    continue
                if names_audit(words, [*map("".join, map(decoded_words, assigned))]):
                    return True
                queue.extend(inner_scripts(words))
    return False


def block_value(
    lines: list[str], idx: int, indent: int, header: str
) -> tuple[str, int]:
    """Return the value of the block scalar at IDX, and the line after it.

    Only a `-` in the header drops the line break at the end of the value.
    """
    block, after, _ = PARSER.read_block_scalar(lines, idx, indent, header, idx + 1, "")
    value = "\n".join(line for _, line in block).rstrip("\n")
    return value if "-" in header else value + "\n", after


def env_entries(
    lines: list[str], where: range
) -> tuple[list[tuple[int, str, str]], list[int]]:
    """Return `(line, key, value)` of each `env:` entry of the mapping at WHERE.

    The first line of WHERE sets the indentation of the mapping's keys. A line
    deeper than the entries of `env:` belongs to the value above it. The second
    list holds each line whose YAML form is not read.
    """
    entries: list[tuple[int, str, str]] = []
    unread: list[int] = []
    key_indent, entry_indent, inside, after_block = -1, -1, False, 0
    for idx in where:
        if idx < after_block:
            continue
        line = PARSER.strip_yaml_comment(lines[idx])
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key_indent = indent if key_indent < 0 else key_indent
        pair = PARSER.split_key_value(line.strip())
        if indent <= key_indent:
            inside, entry_indent = pair is not None and pair[0] == "env", -1
            if inside and pair[1]:
                unread.append(idx + 1)
            continue
        if not inside:
            continue
        entry_indent = indent if entry_indent < 0 else entry_indent
        if indent > entry_indent and entries:
            number, key, value = entries[-1]
            entries[-1] = (number, key, f"{value} {line.strip()}")
        elif pair is None:
            unread.append(idx + 1)
        elif pair[1][:1] in {"|", ">"}:
            value, after_block = block_value(lines, idx, indent, pair[1])
            entries.append((idx + 1, pair[0], value))
        else:
            entries.append((idx + 1, pair[0], PARSER.unquote_scalar(pair[1])))
    return entries, unread


def step_findings(lines: list[str], step, display: str) -> list[str]:
    """Return the findings of one step that runs the audit."""
    # The dash of the item counts as indentation of its first key.
    first = lines[step.lines.start].replace("-", " ", 1)
    body = [*lines[: step.lines.start], first, *lines[step.lines.start + 1 :]]
    entries, unread = env_entries(body, step.lines)
    found = [
        f"{display}:{line}: this form of 'env:' is not supported" for line in unread
    ]
    tokens = [entry for entry in entries if entry[1] in TOKEN_NAMES]
    if not tokens and not unread:
        found.append(
            f"{display}:{step.lineno}: step runs the standards audit without "
            "GITHUB_TOKEN: ${{ github.token }} in its env"
        )
    for line, name, value in tokens:
        if not JOB_TOKEN_RE.fullmatch(value):
            found.append(
                f"{display}:{line}: {name} is not the job token ${{{{ github.token }}}}"
            )
    return found


def wide_findings(
    lines: list[str], where: range, level: str, display: str
) -> list[str]:
    """Return the findings of a job or workflow `env:` around an audit step."""
    entries, unread = env_entries(lines, where)
    found = [
        f"{display}:{line}: this form of 'env:' is not supported" for line in unread
    ]
    for line, name, _ in entries:
        if name in TOKEN_NAMES:
            found.append(
                f"{display}:{line}: {name} at {level} level; set it on the audit step only"
            )
    return found


def check_workflow(text: str, display: str) -> tuple[int, list[str]]:
    """Return the number of audit steps in a workflow, and its findings."""
    scopes, errors = PARSER.parse_workflow_scopes(text, display)
    lines = plain_blanks(text).splitlines()
    audits = 0
    found: list[str] = list(errors)
    for scope in scopes:
        steps = [
            step for step in scope.steps if step.run_text and runs_audit(step.run_text)
        ]
        if not steps:
            continue
        audits += len(steps)
        for step in steps:
            found.extend(step_findings(lines, step, display))
        # Without the line of the job's name, the first line is a key of the job.
        job = range(scope.lines.start + 1, scope.lines.stop)
        found.extend(wide_findings(lines, job, "job", display))
    if audits:
        found.extend(wide_findings(lines, range(len(lines)), "workflow", display))
    return audits, found


def check_texts(texts: dict[str, str]) -> list[str]:
    """Return the findings of all workflows, given as text by name."""
    audits = 0
    found: list[str] = []
    for display, text in texts.items():
        count, findings = check_workflow(text, display)
        audits += count
        found.extend(findings)
    return found if audits or found else [NO_AUDIT]


GOOD = """\
name: Gate
env:
  OTHER: x
jobs:
  gate:
    runs-on: ubuntu
    env:
      REF: abc
    steps:
      - name: Version
        run: standardsctl version
      - name: Audit
        env:
          BASE: origin/master
          GITHUB_TOKEN: ${{ github.token }}
        run: standardsctl audit --base "$BASE"
"""
GRANT_LINE = "          GITHUB_TOKEN: ${{ github.token }}\n"
RUN_LINE = '        run: standardsctl audit --base "$BASE"\n'
MISSING = "without GITHUB_TOKEN"
NOT_JOB = "is not the job token"


def beside(runs: dict[str, str]) -> dict[str, str]:
    """Return the good workflow with each shell line in a step without a token."""
    old = "        run: standardsctl version\n"
    return {
        name: GOOD.replace(old, "        run: |\n          " + line + "\n")
        for name, line in runs.items()
    }


def texts_beside() -> dict[str, str]:
    """Return shell lines that name the audit and do not run it with forge reads."""
    return {
        "argument of grep": 'grep -F "standardsctl audit" log.txt',
        "commit message": "git commit -m 'run standardsctl audit now'",
        "message with a substitution": 'echo "$(date): standardsctl audit"',
        "words of printf": "printf '%s ' standardsctl audit",
        "longer subcommand": "standardsctl audit-log",
        "longer command": "my-standardsctl audit",
        "other make target": "make audit-report build",
        "offline audit": "standardsctl audit --offline",
        "offline make": "make audit AUDIT_FLAGS=--offline",
        "offline make with more flags": 'make audit AUDIT_FLAGS="--offline --base x"',
        "offline make, flag last": "make audit AUDIT_FLAGS='--base x --offline'",
        "offline make by environment": "AUDIT_FLAGS=--offline make audit",
        "offline make, flags added": "make audit AUDIT_FLAGS=--offline AUDIT_FLAGS+=--base=x",
        "offline make, added last": "make audit AUDIT_FLAGS=--base=x AUDIT_FLAGS+=--offline",
        "offline make, flags kept": "make audit AUDIT_FLAGS=--offline AUDIT_FLAGS?=--base=x",
        "offline make, simple": "make audit AUDIT_FLAGS:=--offline",
        "offline make, spaced": "make audit 'AUDIT_FLAGS = --offline'",
        "offline make by env": 'env AUDIT_FLAGS="--base x --offline" make audit',
        "offline make, back on": "make audit AUDIT_FLAGS='--offline=false --offline'",
        "offline audit, back on": "standardsctl audit --offline=false --offline",
        "offline shell command": "bash -c 'standardsctl audit --offline --base \"$B\"'",
        "looked-up program without audit": 'test -x "$(command -v standardsctl)"',
        "quoted text in a shell command": "bash -c 'echo \"standardsctl audit $B\"'",
        "here-document text": "cat <<'END'\n          standardsctl audit\n          END",
    }


def accepted_cases() -> dict[str, str]:
    """Return workflows that must pass."""
    return {
        "good step": GOOD,
        "GH_TOKEN": GOOD.replace("GITHUB_TOKEN:", "GH_TOKEN:"),
        "secrets form": GOOD.replace("github.token", "secrets.GITHUB_TOKEN"),
        "quoted value": GOOD.replace("${{ github.token }}", '"${{ github.token }}"'),
        "comment behind the value": GOOD.replace(
            "github.token }}", "github.token }} # why"
        ),
        "env as first key": GOOD.replace(
            "      - name: Audit\n        env:", "      - env:"
        ),
        "neighbour value over several lines": GOOD.replace(
            "BASE: origin/master",
            "BASE: >-\n            GH_TOKEN: text\n            more text",
        ),
        "echo names the command": GOOD.replace(
            "standardsctl version", 'echo "run standardsctl audit"'
        ),
        "comment names the command": GOOD.replace(
            "run: standardsctl version",
            "run: |\n          true  # standardsctl audit\n",
        ),
        "folded token value": GOOD.replace(
            "GITHUB_TOKEN: ", "GITHUB_TOKEN: >-\n            "
        ),
        "literal token value": GOOD.replace(
            "GITHUB_TOKEN: ", "GITHUB_TOKEN: |-  # why\n            "
        ),
        "CRLF line ends": GOOD.replace("\n", "\r\n"),
        "other subcommand": GOOD.replace("version", "forge check-commits --head audit"),
        "token of a job without audit": GOOD
        + "  other:\n    env:\n      GH_TOKEN: ${{ github.token }}\n"
        + "    steps:\n      - run: gh api rate_limit\n",
        **beside(texts_beside()),
    }


def refused_calls() -> dict[str, tuple[str, str]]:
    """Return each way to call the audit, in a step without a token."""
    bare = GOOD.replace(GRANT_LINE, "")
    runs = {
        "literal run": "        run: |\n          true\n          standardsctl audit\n",
        "folded run": "        run: >\n          standardsctl\n          audit --base x\n",
        "folded stripped run": "        run: >-\n          standardsctl\n          audit\n",
        "continued line": "        run: |\n          standardsctl \\\n            audit\n",
        "praetorctl": "        run: praetorctl audit\n",
        "path and option": '        run: "$HOME/bin/standardsctl" --dir . audit\n',
        "in a condition": "        run: if standardsctl audit; then true; fi\n",
        "behind a pipe": "        run: true | standardsctl audit\n",
        "substitution in echo": '        run: echo "$(standardsctl audit)"\n',
        "in an assignment": '        run: out="$(standardsctl audit)"\n',
        "nested substitution": '        run: echo "$(echo "$(standardsctl audit)")"\n',
        "second substitution": '        run: echo "$(date)" "$(standardsctl audit)"\n',
        "backticks": "        run: echo `standardsctl audit`\n",
        "quoted backticks": '        run: echo "x `standardsctl audit`"\n',
        "Windows name": "        run: bin\\standardsctl.exe audit\n",
        "behind a wrapper": "        run: timeout 60 standardsctl audit\n",
        "go run": "        run: go run example.org/cmd/standardsctl@${{ env.REF }} audit\n",
        "launcher": "        run: sh .config/lefthook/engine.sh audit\n",
        "make audit": "        run: make audit\n",
        "make verify-all": "        run: make -j2 verify-all\n",
        "shell command": "        run: bash -ec 'cd x && standardsctl audit'\n",
        "eval": '        run: eval "standardsctl audit"\n',
        "shell command with a variable": "        run: bash -ec 'standardsctl audit --base \"$BASE\"'\n",
        "eval with a variable": "        run: eval 'standardsctl audit --base \"$BASE\"'\n",
        "escaped quotes": '        run: bash -c "\\"standardsctl\\" audit --base \\"$BASE\\""\n',
        "ANSI-C quotes": "        run: bash -c $'\\'standardsctl\\' audit'\n",
        "shell in a shell": "        run: bash -c 'sh -c \"standardsctl audit $X\"'\n",
        "quoted command word": "        run: '\"$BIN/standardsctl\" audit'\n",
        "program looked up": '        run: "$(command -v standardsctl)" audit\n',
        "program looked up by which": "        run: $(which standardsctl) audit\n",
        "program looked up in backticks": "        run: `command -v standardsctl` audit\n",
        "gmake": "        run: gmake audit\n",
        "subshell": "        run: (cd x; standardsctl audit)\n",
        "make with other flags": '        run: make audit AUDIT_FLAGS="--base x"\n',
        "make flags set back": "        run: AUDIT_FLAGS=--offline make audit AUDIT_FLAGS=\n",
        "make flags kept": "        run: make audit AUDIT_FLAGS=--base=x AUDIT_FLAGS?=--offline\n",
        "make flags perhaps set": "        run: make audit AUDIT_FLAGS?=--offline\n",
        "make flags from a command": "        run: make audit AUDIT_FLAGS=--offline 'AUDIT_FLAGS!=echo'\n",
        "make flags printed": "        run: make audit 'AUDIT_FLAGS!=echo --offline'\n",
        "make flags set back, spaced": "        run: make audit AUDIT_FLAGS=--offline 'AUDIT_FLAGS = '\n",
        "make offline taken back": "        run: make audit AUDIT_FLAGS=--offline AUDIT_FLAGS+=--offline=false\n",
        "offline taken back": "        run: standardsctl audit --offline -offline=0\n",
        "make flags for the engine": "        run: AUDIT_FLAGS=--offline standardsctl audit\n",
    }
    return {name: (bare.replace(RUN_LINE, run), MISSING) for name, run in runs.items()}


def refused_grants() -> dict[str, tuple[str, str]]:
    """Return each way to get the token wrong, with a part of the expected finding."""
    bare = GOOD.replace(GRANT_LINE, "")
    wrong = "        env:\n" + GRANT_LINE
    return {
        "missing token": (bare, MISSING),
        "commented-out token": (
            GOOD.replace(GRANT_LINE, "          # " + GRANT_LINE.strip() + "\n"),
            MISSING,
        ),
        "token on the wrong step": (
            bare.replace("version\n", "version\n" + wrong),
            MISSING,
        ),
        "second audit step": (
            GOOD + "      - run: standardsctl audit\n",
            ":17: step runs",
        ),
        "empty token": (GOOD.replace("${{ github.token }}", ""), NOT_JOB),
        "other value": (GOOD.replace("github.token", "secrets.PAT"), NOT_JOB),
        "text around the token": (
            GOOD.replace("${{ github.token }}", "x${{ github.token }}"),
            NOT_JOB,
        ),
        "token value over several lines": (
            GOOD.replace("github.token }}\n", "github.token }}\n            more\n"),
            NOT_JOB,
        ),
        "token value with a line break": (
            GOOD.replace("GITHUB_TOKEN: ", "GITHUB_TOKEN: |\n            "),
            NOT_JOB,
        ),
        "comment inside the token value": (
            GOOD.replace("GITHUB_TOKEN: ", "GITHUB_TOKEN: >-\n            # why "),
            NOT_JOB,
        ),
        "merge key in the step env": (
            GOOD.replace("BASE: origin/master", "<<: *shared"),
            "unsupported YAML",
        ),
        "env line without a key": (
            GOOD.replace("BASE: origin/master", "BASE"),
            "not supported",
        ),
    }


def refused_places() -> dict[str, tuple[str, str]]:
    """Return tokens outside the step, unread YAML and workflows without an audit."""
    bare = GOOD.replace(GRANT_LINE, "")
    return {
        "token at job level": (
            GOOD.replace("      REF: abc\n", "      GH_TOKEN: x\n"),
            "at job level",
        ),
        "token at workflow level": (
            GOOD.replace("  OTHER: x\n", "  GITHUB_TOKEN: x\n"),
            "at workflow level",
        ),
        "flow env at job level": (
            GOOD.replace("    env:\n      REF: abc\n", "    env: {GH_TOKEN: x}\n"),
            "not supported",
        ),
        "flow env of the step": (
            bare.replace(
                "        env:\n          BASE: origin/master\n", "        env: {A: b}\n"
            ),
            ":13: this form of 'env:' is not supported",
        ),
        "only a search for the text": (
            GOOD.replace("standardsctl audit", 'grep "standardsctl audit" x'),
            NO_AUDIT,
        ),
        "only an offline audit": (GOOD.replace("audit", "audit --offline"), NO_AUDIT),
        "action instead of a command": (
            GOOD.replace(RUN_LINE, "        uses: example/audit@v1\n"),
            NO_AUDIT,
        ),
        "no audit step": (GOOD.replace("audit --base", "version --base"), NO_AUDIT),
        "no jobs": ("name: Gate\n", "no top-level 'jobs:'"),
    }


def run_self_test() -> int:
    """Check every planted workflow in both directions."""
    failures: list[str] = []
    accepted = accepted_cases()
    refused = refused_calls() | refused_grants() | refused_places()
    for name, text in accepted.items():
        if text == GOOD and name != "good step":
            failures.append(f"{name}: the case does not change the workflow")
        failures.extend(
            f"{name}: unexpected {item}" for item in check_texts({"gate.yml": text})
        )
    for name, (text, expected) in refused.items():
        found = check_texts({"gate.yml": text})
        if not any(expected in item for item in found):
            failures.append(f"{name}: expected {expected!r}, got {found}")
    if check_texts({}) != [NO_AUDIT]:
        failures.append("no workflow at all: not refused")
    if failures:
        sys.stderr.write("self-test failures:\n  " + "\n  ".join(failures) + "\n")
        return 1
    print(f"self-test passed ({len(accepted)} accepted, {len(refused) + 1} refused)")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Check the workflows of this repository, or run the self-test."""
    parser = argparse.ArgumentParser(
        description="Require the job token on each standards audit step."
    )
    parser.add_argument(
        "--self-test", action="store_true", help="run the planted cases"
    )
    if parser.parse_args(argv).self_test:
        return run_self_test()
    paths = sorted(
        path for path in WORKFLOWS.glob("*") if path.suffix in WORKFLOW_SUFFIXES
    )
    texts = {
        f".github/workflows/{path.name}": path.read_text(encoding="utf-8")
        for path in paths
    }
    findings = check_texts(texts)
    if findings:
        sys.stderr.write("\n".join(findings) + "\n")
        return 1
    print(f"standards audit steps carry the job token ({len(texts)} workflows read)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
