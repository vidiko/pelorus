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
- such a step or its job has an `if:`, which may skip the audit while the gate passes;
- no workflow runs the audit at all, so this check would guard nothing.

The audit counts only as the program that a command runs, directly or behind a
wrapper of `RUNNERS`, a shell, `eval` or `praetorctl admit --`. Its name as an
argument of any other program is text. An audit with `--offline` reads no forge,
so it needs no token and does not count.

Limits: a call inside a here-document, a script, a composite action or a variable
is not seen, nor is one behind a program that `RUNNERS` does not list, in the text
of `env -S` or `trap`, in a process substitution `<(...)`, piped into a shell, or in
another make target. `AUDIT_FLAGS` is read from the make call itself, not from
`export` or `env:`. A command that takes the token away again, such as
`unset GITHUB_TOKEN` or `env -i`, is not refused. Neither is a job that `needs:`
skips, a workflow that a `paths:` filter or the `if:` of a calling job skips, or an
audit whose failure `continue-on-error` or the shell text hides.
A quoted value over several lines is read if it starts on the line of its key and each
line before it has a simple form: a key of one word, a plain or quoted value, a block,
or a flow value on one line. Otherwise, text in it that looks like a key counts as a
key and may be refused.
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
    ASSIGN_WORD_RE,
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
# The options of make whose value is the next word, which is then no target.
MAKE_VALUES = frozenset({"-C", "-f", "-I", "-o", "-W"})
# The head of a shell function; its body is read like any other text.
FUNCTION_RE = re.compile(
    r"\bfunction\s+[\w-]+\s*(?:\(\s*\)\s*)?(?=\{)|\b[\w-]+\s*\(\s*\)\s*(?=\{)"
)
# The shell reader drops these words and would leave their options. It keeps a path.
DROPPED_RE = re.compile(r"(?<![\w./\\-])(time|exec|command|env)(?=\s)")
SHELLS = frozenset({"sh", "bash", "dash", "zsh"})
SHELL_VALUES = frozenset({"--rcfile", "--init-file"})
# Each program that runs the command in its arguments: the options whose value is
# the next word, and the number of operands before that command.
RUNNERS: dict[str, tuple[frozenset[str], int]] = {
    ".": (frozenset(), 0),
    "source": (frozenset(), 0),
    "builtin": (frozenset(), 0),
    "command": (frozenset(), 0),
    "coproc": (frozenset(), 0),
    "exec": (frozenset({"-a"}), 0),
    "nohup": (frozenset(), 0),
    "setsid": (frozenset(), 0),
    "time": (frozenset({"-f", "-o", "--format", "--output"}), 0),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "ionice": (frozenset({"-c", "-n", "--class", "--classdata"}), 0),
    "stdbuf": (frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}), 0),
    "env": (frozenset({"-u", "-C", "--unset", "--chdir"}), 0),
    "sudo": (frozenset({"-u", "-g", "-D", "--user", "--group", "--chdir"}), 0),
    "flock": (frozenset({"-E", "-w", "--conflict-exit-code", "--timeout"}), 1),
    "timeout": (frozenset({"-k", "-s", "--kill-after", "--signal"}), 1),
    "xargs": (frozenset({"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"}), 0),
    # The operand of go is its subcommand, see GO_RUNS.
    "go": (frozenset({"-C", "-exec", "-mod", "-modfile", "-p", "-tags"}), 1),
}
GO_RUNS = frozenset({"run", "tool"})
# After the lock file, one of these makes flock hand the next word to a shell.
FLOCK_SCRIPT = frozenset({"-c", "--command"})
# A list dash or several before a line's text.
DASHES_RE = re.compile(r"\s*(?:-\s+)*")
# The rest of a quoted YAML string on one line, up to the quote that ends it.
STRING_END_RES = {
    '"': re.compile(r'(?:[^"\\]|\\.)*"'),
    "'": re.compile(r"(?:[^']|'')*'(?!')"),
}
# The line forms that `opened_value` follows. Any other form stops the reading.
SIMPLE_KEY_RE = re.compile(r"""(?:[\w.-]+|"[\w.-]+"|'[\w.-]+'):(?:\s+|$)""")
SIMPLE_VALUE_RE = re.compile(r"(?:-|---|[\w./$](?:[^:]|:(?!\s|$))*)?")
_FLOW_ITEM = r"""\s*(?:"[^"\\]*"\s*|'[^']*'\s*|[^\s"'\[\]{},][^"'\[\]{},]*)?"""
SIMPLE_FLOW_RE = re.compile(rf"[\[{{]{_FLOW_ITEM}(?:,{_FLOW_ITEM})*[\]}}]")
# The programs that take `NAME=value` words before the command.
SETTERS = frozenset({"env", "sudo"})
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


def program(word: str) -> str:
    """Return the name of the program in a command word, without folder and ref."""
    return re.split(r"[/\\]", word.split("@")[0])[-1]


def shell_start(words: list[str]) -> tuple[int, bool]:
    """Return the place of the first operand of a shell, and whether `-c` is set.

    That operand is the script text with `-c`, and a script file without. Every
    later word is an argument of the script. The place is 0 without an operand.
    """
    takes_text, skip = False, False
    for at, word in enumerate(words[1:], 1):
        if skip:
            skip = False
        elif word.startswith("--"):
            skip = word in SHELL_VALUES
        elif len(word) > 1 and word[0] in "-+":
            takes_text = takes_text or (word[0] == "-" and "c" in word)
            skip = "o" in word.lower()
        else:
            return at, takes_text
    return 0, takes_text


def runner_start(words: list[str]) -> int:
    """Return the place of the command that a wrapper runs; 0 if it is no wrapper."""
    name = program(words[0])
    if ENGINE_RE.fullmatch(name) and words[1:2] == ["admit"] and "--" in words:
        return (words.index("--") + 1) % len(words)
    if name not in RUNNERS or (name == "go" and GO_RUNS.isdisjoint(words[1:])):
        return 0
    if name == "command" and words[1:2] in (["-v"], ["-V"]):
        return 0  # It looks the name up, and runs nothing.
    valued, operands = RUNNERS[name]
    skip = False
    for at, word in enumerate(words[1:], 1):
        if skip or word.startswith("-"):
            skip = not skip and word in valued
        elif name in SETTERS and ASSIGN_WORD_RE.match(word):
            continue
        elif operands:
            operands -= 1
        else:
            return at
    return 0


def executed(words: list[str]) -> tuple[int, str]:
    """Return the place of the program these words run in the end, and a script.

    The script is the text that `sh -c`, `flock FILE -c` or `eval` runs, or "".
    """
    at = 0
    for _ in words:
        rest = words[at:]
        name = program(rest[0])
        if name == "eval":
            return at, " ".join(rest[1:])
        shell = name in SHELLS
        step, takes_text = shell_start(rest) if shell else (runner_start(rest), False)
        if takes_text:
            return at, rest[step] if step else ""
        if not step:
            break
        if name == "flock" and rest[step - 1] in FLOCK_SCRIPT:
            return at, rest[step]
        at += step
    return at, ""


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


def names_audit(words: list[str], before: list[str]) -> bool:
    """Tell whether these words, from the program on, are a call of the audit.

    BEFORE holds the assignments and wrappers ahead. Only make reads AUDIT_FLAGS.
    """
    name, rest = program(words[0]), words[1:]
    if name in MAKES:
        targets = {word for last, word in zip(words, rest) if last not in MAKE_VALUES}
        return not MAKE_TARGETS.isdisjoint(targets) and not make_is_offline(
            [*before, *words]
        )
    if not ENGINE_RE.fullmatch(name) or is_offline(rest):
        return False
    # Global options stand before the subcommand, each with at most one value.
    for last, word in zip(["", *rest], rest):
        if word == "audit":
            return True
        if not word.startswith("-") and not last.startswith("-"):
            break
    return False


def runs_audit(run_text: str) -> bool:
    """Tell whether shell text runs the audit; its name in an argument is no call."""
    queue = [EXPRESSION_RE.sub("X", run_text)]
    # Each inner script is shorter than the text around it, so the queue ends.
    for script in queue:
        plain = FUNCTION_RE.sub("", LOOKUP_RE.sub(r"\1", script))
        for command in split_script(DROPPED_RE.sub(r"/\1", plain)):
            for stage in stage_parts(command):
                text, inner = cut_substitutions(stage.text)
                queue.extend(inner)
                masked = Command(text, stage.flat)
                words = decoded_words(without_redirects(masked))
                if not words:
                    continue
                at, inner_script = executed(words)
                before = [
                    "".join(decoded_words(item))
                    for item in split_assignments(masked)[0]
                ]
                if inner_script:
                    queue.append(inner_script)
                elif names_audit(words[at:], [*before, *words[:at]]):
                    return True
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


def opened_value(text: str) -> str | None:
    """Return the quote or the `|` of the value that TEXT opens for later lines.

    It is empty for a value that ends here or is plain. None stands for any form
    outside the simple ones, since it may open a string unseen.
    """
    start = DASHES_RE.match(text).end()
    key = SIMPLE_KEY_RE.match(text, start)
    value = text[key.end() if key else start :]
    first = value[:1]
    if first in STRING_END_RES:
        end = STRING_END_RES[first].match(value, 1)
        if end is None:
            return first if key else None
        return "" if end.end() == len(value) else None
    if first in {"|", ">"}:
        return "|" if key else None
    is_simple = SIMPLE_VALUE_RE.fullmatch(value) or SIMPLE_FLOW_RE.fullmatch(value)
    return "" if is_simple else None


def without_string_rests(lines: list[str]) -> list[str]:
    """Return LINES with an empty line for each later line of a quoted value.

    Such a line may look like a key. From the first form that is not read, and in a
    string without an end, every line stays: a refusal too many hides no condition.
    """
    kept = list(lines)
    quote, opened_at, block_indent = "", 0, -1
    for idx, line in enumerate(lines):
        if quote:
            if STRING_END_RES[quote].match(line):
                kept[opened_at + 1 : idx + 1] = [""] * (idx - opened_at)
                quote = ""
            continue
        text = PARSER.strip_yaml_comment(line).rstrip()
        indent = len(line) - len(line.lstrip(" "))
        if not text or 0 <= block_indent < indent:
            continue
        opened = opened_value(text)
        if opened is None:
            break
        block_indent = DASHES_RE.match(text).end() if opened == "|" else -1
        quote, opened_at = opened.strip("|"), idx
    return kept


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


def condition_findings(lines: list[str], where: range, display: str) -> list[str]:
    """Return a finding for each `if:` among the keys of the mapping at WHERE.

    GitHub counts a skipped job as passed, and a skipped step fails no job.
    """
    key_indent = -1
    found: list[str] = []
    for idx in where:
        line = PARSER.strip_yaml_comment(lines[idx])
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key_indent = indent if key_indent < 0 else key_indent
        pair = PARSER.split_key_value(line.strip())
        if indent == key_indent and pair is not None and pair[0] == "if":
            found.append(
                f"{display}:{idx + 1}: 'if:' may skip the standards audit; "
                "set none on its step or job"
            )
    return found


def step_findings(lines: list[str], step, display: str) -> list[str]:
    """Return the findings of one step that runs the audit."""
    # The dash of the item counts as indentation of its first key.
    first = lines[step.lines.start].replace("-", " ", 1)
    body = [*lines[: step.lines.start], first, *lines[step.lines.start + 1 :]]
    entries, unread = env_entries(body, step.lines)
    found = [
        f"{display}:{line}: this form of 'env:' is not supported" for line in unread
    ]
    found.extend(condition_findings(body, step.lines, display))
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
    lines = without_string_rests(plain_blanks(text).splitlines())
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
        found.extend(condition_findings(lines, job, display))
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
        "offline flock script": "flock lock -c 'make audit AUDIT_FLAGS=--offline'",
        "offline shell command": "bash -c 'standardsctl audit --offline --base \"$B\"'",
        "looked-up program without audit": 'test -x "$(command -v standardsctl)"',
        "quoted text in a shell command": "bash -c 'echo \"standardsctl audit $B\"'",
        "arguments of grep": "grep -F standardsctl audit",
        "wrapped grep": "timeout 5 grep -F standardsctl audit",
        "make as an argument": "grep -F make audit",
        "eval as an argument": "grep eval 'standardsctl audit'",
        "shell as an argument": "grep sh -c 'standardsctl audit'",
        "operand of a shell command": "sh -c ':' 'standardsctl audit'",
        "operands of a shell command": "bash -ec ':' sh standardsctl audit",
        "argument of a script": "bash tool.sh -c 'standardsctl audit'",
        "value of a shell option": "bash -o 'standardsctl audit' -c ':'",
        "names looked up": "command -v standardsctl audit",
        "folder of make": "make -C audit build",
        "other go subcommand": "go vet ./cmd/standardsctl audit",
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
        "condition on another step": GOOD.replace("- name: Version\n", "- if: false\n"),
        "condition of another job": GOOD
        + "  other:\n    if: false\n    steps:\n      - run: true\n",
        "condition as text": GOOD.replace(
            RUN_LINE, "        run: |\n          if: x\n          standardsctl audit\n"
        ),
        "variable named like the condition": GOOD.replace(
            "BASE: origin/master", "if: x"
        ),
        **string_rests("        if: this is text\n"),
        "CRLF line ends": GOOD.replace("\n", "\r\n"),
        "other subcommand": GOOD.replace("version", "forge check-commits --head audit"),
        "token of a job without audit": GOOD
        + "  other:\n    env:\n      GH_TOKEN: ${{ github.token }}\n"
        + "    steps:\n      - run: gh api rate_limit\n",
        **beside(texts_beside()),
    }


def runs_behind() -> dict[str, str]:
    """Return `run:` lines that call the audit behind another program."""
    return {
        "behind a wrapper with options": "        run: timeout -k 5 60 standardsctl audit\n",
        "behind two wrappers": "        run: sudo -u ci A=b nice -n 5 standardsctl audit\n",
        "behind env": "        run: env -u X A=b standardsctl audit\n",
        "behind exec with options": "        run: exec -a x standardsctl audit\n",
        "behind flock": "        run: flock -w 5 lock make audit\n",
        "behind flock, as a script": "        run: flock -n lock -c 'make audit'\n",
        "behind flock, long option": "        run: flock lock --command 'cd x && make audit'\n",
        "behind time": "        run: time -p standardsctl audit\n",
        "behind xargs": "        run: true | xargs -n 1 standardsctl audit\n",
        "behind admit": "        run: praetorctl admit -- praetorctl audit\n",
        "shell command behind a wrapper": "        run: timeout 9 sh -c 'standardsctl audit'\n",
        "shell command with options": "        run: bash -eo pipefail -c 'standardsctl audit' x\n",
        "shell command, options last": "        run: bash -c -e 'standardsctl audit'\n",
        "launcher with options": "        run: bash --norc -eo pipefail engine.sh audit\n",
        "go run with options": "        run: go run -mod mod ./cmd/standardsctl audit\n",
    }


def string_rests(inner: str) -> dict[str, str]:
    """Return step and job names over several lines, with the line INNER in them."""
    steps = "    steps:\n"
    step = "- name: Audit\n"
    job = inner[4:]
    return {
        "step name in double quotes": GOOD.replace(
            step, f'- name: "Audit \\"x\n{inner}        \\"end"\n'
        ),
        "step name behind a block": GOOD.replace(
            "run: standardsctl version", "run: |\n          true"
        ).replace(step, f'- name: "Audit\n{inner}        end"\n'),
        "step name behind a flow value": GOOD.replace(
            "env:\n  OTHER", "on: [push, 'x']  # it's\nenv:\n  OTHER"
        ).replace(step, f'- name: "Audit\n{inner}        end"\n'),
        "step name in single quotes": GOOD.replace(
            step, f"- name: 'Audit''s\n{inner}        it''s end'  # why\n"
        ),
        "job name in double quotes": GOOD.replace(
            steps, f'    name: "Gate\n{job}    end"\n{steps}'
        ),
        "job name in single quotes": GOOD.replace(
            steps, f"    name: 'Gate\n{job}    end'\n{steps}"
        ),
    }


def refused_strings() -> dict[str, tuple[str, str]]:
    """Return conditions beside a quote that hides none of them."""
    real = "        if: false\n"
    expected = "'if:' may skip the standards audit"
    texts = {
        f"condition behind a {name}": text.replace(RUN_LINE, real + RUN_LINE)
        for name, text in string_rests("        x\n").items()
        if name.startswith("step")
    }
    texts |= {
        f"condition behind a {name}": text.replace(
            "    steps:\n", "    if: false\n    steps:\n"
        )
        for name, text in string_rests("        x\n").items()
        if name.startswith("job")
    }
    openers = {
        "a closed string": 'name: "a"\n',
        "a string with an escaped end": "name: 'it''s'\n",
        "a quote in a plain value": 'name: a "b\n',
        "a quote in a comment": 'name: a  # b: "c\n',
        "a quote in a block": 'name: |\n          a: "b\n',
        "a quote in a folded block": "name: >-  # why\n          a: 'b\n",
        "a string without an end": 'name: "a\n',
        "a quote on a later line": 'name: a\n          "b\n',
        "a string on its own line": 'name:\n          "a\n          x: \'b"\n',
        "a string in a list": 'x:\n          - "a\n          x: \'b"\n',
        "a string in a flow value": 'x: {a: "b\n          c: \'d"}\n',
        "a tagged string": 'x:\n          - !!str "a: "\n',
        "an anchored string": 'x:\n          - &a "a: "\n',
        "a key with a space": 'a b: "a\n          x: \'b"\n',
        "a quoted key with a space": '"a b": "a\n          x: \'b"\n',
        "a quote inside a flow item": "x: [a 'b, 'c]\n          x: \"d']\n",
        "a flow value over lines": 'x: [\n          a, "b\n          c: \'d"]\n',
        "a block header on its own line": "name:\n            |\n          x: 'b\n",
    }
    run = RUN_LINE.replace('"$BASE"', "x")
    # The last lines close what a wrong reading of the opener leaves open.
    close = run + "        # \"\n        # '\n"
    for name, opener in openers.items():
        text = GOOD.replace(RUN_LINE, run if "without" in name else close)
        texts[f"condition behind {name}"] = text.replace("name: Audit\n", opener + real)
    return {name: (text, expected) for name, text in texts.items()}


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
        "in a function with a keyword": "        run: 'function f { standardsctl audit; }; f'\n",
        "behind a negation": "        run: '! standardsctl audit'\n",
        "in a function": "        run: 'f() { standardsctl audit; }; f'\n",
        "in a subshell, first": "        run: (standardsctl audit)\n",
        "behind a redirect": "        run: '>log standardsctl audit'\n",
        "make in a folder": "        run: make -C x audit\n",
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
    runs |= runs_behind()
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
        "condition on the step": (
            GOOD.replace(RUN_LINE, "        if: false\n" + RUN_LINE),
            ":16: 'if:' may skip the standards audit",
        ),
        "condition as first key of the step": (
            GOOD.replace("- name: Audit\n", "- if: always()\n"),
            ":12: 'if:' may skip the standards audit",
        ),
        "condition on the job": (
            GOOD.replace("    steps:\n", "    if: github.ref == 'x'\n    steps:\n"),
            ":9: 'if:' may skip the standards audit",
        ),
        "quoted condition key": (
            GOOD.replace("    steps:\n", "    'if': false\n    steps:\n"),
            ":9: 'if:' may skip the standards audit",
        ),
        "only a search for the text": (
            GOOD.replace("standardsctl audit", 'grep "standardsctl audit" x'),
            NO_AUDIT,
        ),
        "only arguments of grep": (
            GOOD.replace("standardsctl audit", "grep -F standardsctl audit"),
            NO_AUDIT,
        ),
        "only an operand of a shell command": (
            GOOD.replace("standardsctl audit", "sh -c ':' 'standardsctl audit'"),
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
    refused = refused_calls() | refused_grants() | refused_places() | refused_strings()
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
