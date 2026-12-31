#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Refuse a workflow step that runs the standards audit without the job token.

The audit reads a shared Renovate preset over the forge API. Without a token the
read is anonymous, and a runner address over the anonymous limit gets HTTP 403,
which fails the gate for no reason in the change under test.

Findings, for `.github/workflows/*.{yml,yaml}`:
- a step that runs `standardsctl audit` or `praetorctl audit` has no
  `GITHUB_TOKEN` or `GH_TOKEN` in its own `env:`;
- such a token is anything but `${{ github.token }}` or `${{ secrets.GITHUB_TOKEN }}`;
- the job or the workflow of such a step sets one of the two names, which hands
  the token to steps that do not need it;
- no workflow runs the audit at all, so this check would guard nothing.

Limits: a call inside a here-document, a script, a composite action or a variable
is not seen. YAML that `check-step-outputs.py` does not read fails with `file:line`.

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
    command_word,
    normal_word,
    plain_blanks,
    split_script,
    stage_parts,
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
# The engine, its global options (each with at most one value), then `audit`.
AUDIT_RE = re.compile(
    r"(?<![\w-])(?:standardsctl|praetorctl)(?:\.exe)?[\"']?\s+"
    r"(?:-\S+\s+(?:(?!audit\b)[^-\s]\S*\s+)?)*[\"']?audit(?![\w-])"
)
PRINTERS = frozenset({"echo", "printf"})
NO_AUDIT = "no workflow step runs the standards audit; this check guards nothing"


def runs_audit(run_text: str) -> bool:
    """Tell whether shell text calls the audit; printing its name is no call."""
    for command in split_script(run_text):
        for stage in stage_parts(command):
            text = stage.text
            prints = normal_word(command_word(stage)) in PRINTERS
            if prints and "$(" not in text and "`" not in text:
                continue
            if AUDIT_RE.search(text):
                return True
    return False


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
    key_indent, entry_indent, inside = -1, -1, False
    for idx in where:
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
        "other subcommand": GOOD.replace("version", "forge check-commits --head audit"),
        "token of a job without audit": GOOD
        + "  other:\n    env:\n      GH_TOKEN: ${{ github.token }}\n"
        + "    steps:\n      - run: gh api rate_limit\n",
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
            "not supported",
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
