#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Refuse a workflow job that needs repository files before it checks them out.

A step with `uses: ./...` reads an action from the workspace. Before
actions/checkout the workspace is empty and the job dies with "Can't find
'action.yml'". Issue #672: seven draft gates did that, so a draft pull request
showed that error instead of the annotation the checkpoint tool recognises.

Rules, per job:

* a step may use a local action only after an actions/checkout step;
* a draft gate, known by its name or by any use of `pull_request.draft`
  other than `!= true`, is the first step and carries exactly DRAFT_STEP, the
  text .config/lefthook/scripts/checkpoint.py expects;
* a `uses:` with a local path in any other place or notation is refused.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DRAFT_NAME = "Stop on a draft pull request"
DRAFT_STEP = """\
      - name: Stop on a draft pull request
        if: github.event.pull_request.draft == true
        shell: bash
        env:
          TITLE: Gate not run on a draft
          MESSAGE: >-
            The gate did not run because the pull request is a draft.
            It runs when the pull request is marked ready for review.
        run: |
          echo "::error title=$TITLE::$MESSAGE"
          echo "$MESSAGE" >> "$GITHUB_STEP_SUMMARY"
          exit 1
"""
# In a ready-only condition, `!= true` ends the line, a comment or `&&` follows it.
GATE_RE = re.compile(
    rf"{re.escape(DRAFT_NAME)}"
    r"|\bpull_request\.draft\b(?! != true(?: &&|\s+#|\s*$))"
)
# Any key at the job level starts a new job, however the key is written.
JOB_RE = re.compile(r"^  [^\s#]")
STEP_USES_RE = re.compile(r"^(?:      - |        )uses:\s+([^\s\"'#]+)\s*(?:#.*)?$")
REUSABLE_RE = re.compile(r"^    uses:\s+\./\.github/workflows/[\w.-]+\.yml\s*(?:#.*)?$")
LOCAL_USES_RE = re.compile(r"\buses[\"']?\s*:\s*[\"']?\.{1,2}/")


def job_steps(text: str) -> list[tuple[int, list[str]]]:
    """Return every step as (line number, lines); line number 0 marks a new job."""
    steps: list[tuple[int, list[str]]] = []
    inside = False
    for number, line in enumerate(text.splitlines(), 1):
        if JOB_RE.match(line):
            steps.append((0, []))
            inside = False
        elif line.startswith("      - "):
            steps.append((number, [line]))
            inside = True
        elif inside and (not line.strip() or line.startswith("       ")):
            steps[-1][1].append(line)
        elif line.strip() and not line.lstrip().startswith("#"):
            inside = False
    return steps


def step_errors(number: int, lines: list[str], first: bool, ready: bool) -> list[str]:
    """Check one step; `ready` says that an earlier step checked the source out."""
    errors = []
    uses = [m.group(1) for m in map(STEP_USES_RE.match, lines) if m]
    if not ready and any(u.startswith("./") for u in uses):
        errors.append(f"line {number}: local action used before actions/checkout")
    if any(GATE_RE.search(line) for line in lines):
        body = [line for line in lines if line.strip()]
        while body and body[-1].lstrip().startswith("#"):
            body.pop()
        if body != DRAFT_STEP.splitlines():
            errors.append(f"line {number}: the draft step is not the agreed text")
        if not first:
            errors.append(f"line {number}: the draft step must be the first step")
    return errors


def validate(text: str) -> list[str]:
    """Return every finding in one workflow file."""
    errors = []
    for number, line in enumerate(text.splitlines(), 1):
        known = STEP_USES_RE.match(line) or REUSABLE_RE.match(line)
        comment = line.lstrip().startswith("#")
        if LOCAL_USES_RE.search(line) and not known and not comment:
            errors.append(f"line {number}: local uses in a form this check cannot read")
    first, ready = True, False
    for number, lines in job_steps(text):
        if number == 0:
            first, ready = True, False
            continue
        errors.extend(step_errors(number, lines, first, ready))
        first = False
        ready = ready or any(
            m.group(1).startswith("actions/checkout@")
            for m in map(STEP_USES_RE.match, lines)
            if m
        )
    return errors


CASE_HEAD = "jobs:\n  one:\n    runs-on: x\n    steps:\n"
CASE_CHECKOUT = f"      - uses: actions/checkout@{'0' * 40} # v7\n"


def planted_gate_cases() -> dict[str, tuple[str, str | None]]:
    """Return draft gates in another place or with another text."""
    head, checkout = CASE_HEAD, CASE_CHECKOUT
    return {
        "gate name after its condition": (
            head
            + checkout
            + "      - if: always()\n"
            + f"        name: {DRAFT_NAME}\n"
            + "        run: exit 0\n",
            "not the agreed text",
        ),
        "gate after checkout": (head + checkout + DRAFT_STEP, "must be the first step"),
        "gate with another message": (
            head + DRAFT_STEP.replace("is a draft.", "is a sketch."),
            "not the agreed text",
        ),
        "gate under another name": (
            head + DRAFT_STEP.replace(DRAFT_NAME, "Draft gate"),
            "not the agreed text",
        ),
        "gate that starts with its condition": (
            head
            + "      - if: github.event.pull_request.draft == true\n"
            + "        run: exit 1\n",
            "not the agreed text",
        ),
        "gate that also runs on ready pull requests": (
            head
            + "      - if: github.event.pull_request.draft != true || always()\n"
            + "        run: exit 1\n",
            "not the agreed text",
        ),
        "no comment without a blank": (
            head
            + "      - if: github.event.pull_request.draft != true#x\n"
            + "        run: exit 1\n",
            "not the agreed text",
        ),
        "gate that passes": (
            head + DRAFT_STEP.replace("          exit 1\n", ""),
            "not the agreed text",
        ),
    }


def planted_cases() -> dict[str, tuple[str, str | None]]:
    """Return workflow text and the expected finding, None for a clean form."""
    head, checkout = CASE_HEAD, CASE_CHECKOUT
    named = f"      - name: Source\n        uses: actions/checkout@{'0' * 40} # v7\n"
    local = "      - name: Load\n        uses: ./.github/actions/load-build-config\n"
    old_gate = (
        f"      - name: {DRAFT_NAME}\n"
        "        if: github.event.pull_request.draft == true\n"
        "        uses: ./.github/actions/draft-gate\n"
    )
    before = "local action used before actions/checkout"
    return {
        "gate, checkout, local action": (head + DRAFT_STEP + checkout + local, None),
        "step for ready pull requests": (
            head
            + DRAFT_STEP
            + checkout
            + "      - if: github.event.pull_request.draft != true && matrix.a == 'b'\n",
            None,
        ),
        "ready condition with a comment": (
            head
            + checkout
            + "      - name: Build\n"
            + "        if: github.event.pull_request.draft != true # skip drafts\n"
            + "        run: make\n",
            None,
        ),
        "named checkout": (head + named + local, None),
        "reusable call": ("jobs:\n  a:\n    uses: ./.github/workflows/ci.yml\n", None),
        "local action first": (head + local + checkout, before),
        "issue 672 gate": (head + old_gate + checkout, before),
        "checkout of another job": (
            head + checkout + "  two:\n    steps:\n" + local,
            before,
        ),
        "checkout of a job before a quoted key": (
            head + checkout + '  "two":\n    steps:\n' + local,
            before,
        ),
        "quoted path": (head + local.replace("./", '"./', 1) + checkout, "cannot read"),
        "flow notation": (head + "      - {uses: ./a}\n" + checkout, "cannot read"),
        "other indentation": (
            head + "    - uses: ./a\n" + checkout,
            "cannot read",
        ),
    }


def self_test() -> list[str]:
    """Plant each defect; the clean forms must pass."""
    failures = []
    for name, (text, expected) in (planted_cases() | planted_gate_cases()).items():
        errors = validate(text)
        if expected is None and errors:
            failures.append(f"self-test: {name} was refused: {errors}")
        elif expected is not None and not any(expected in e for e in errors):
            failures.append(f"self-test: {name} was accepted")
    return failures


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    errors = self_test() if args.self_test else []
    paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    if not paths:
        errors.append(f"no workflow found in {WORKFLOWS}")
    for path in paths:
        found = validate(path.read_text(encoding="utf-8"))
        errors.extend(f"{path.relative_to(ROOT)}: {error}" for error in found)
    for error in errors:
        print(f"local action order: {error}", file=sys.stderr)
    if not errors:
        print(f"local action order: {len(paths)} workflows ok")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
