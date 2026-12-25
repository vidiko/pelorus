#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check that every required check also runs for a merge group.

A merge queue waits for each required check on the merge group's own ref. A
workflow without the merge_group trigger never reports there, so the group
stalls. The required names come from .github/rulesets/main.json.

Usage:
    check-merge-group.py
    check-merge-group.py --self-test
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
ON_RE = re.compile(r"^(?:on|'on'|\"on\"):[ ]*(?:#.*)?$")
JOB_NAME_RE = re.compile(r"^    name:[ ]+(.+?)[ ]*$", re.MULTILINE)
EXPRESSION_RE = re.compile(r"\$\{\{.*?\}\}")
STEP_RE = re.compile(r"^      - ", re.MULTILINE)
# Empty in a merge group run: the diff base there is merge_group.base_sha.
BASE_RE = re.compile(r"github\.(?:base_ref|event\.before)\b")
PULL_REQUEST_ONLY_RE = re.compile(
    r"^        if: github\.event_name == 'pull_request'$", re.MULTILINE
)
TRIGGER_KEYS = frozenset({"types: [checks_requested]"})


def required_contexts(ruleset: str) -> list[str]:
    """Return the required status check names of a ruleset document."""
    names = [
        check["context"]
        for rule in json.loads(ruleset)["rules"]
        if rule["type"] == "required_status_checks"
        for check in rule["parameters"]["required_status_checks"]
    ]
    if not names:
        raise ValueError("ruleset names no required status check")
    return names


def job_matches(name: str, context: str) -> bool:
    """Tell whether a job name, matrix expressions included, reports context."""
    parts = [re.escape(part) for part in EXPRESSION_RE.split(name)]
    return re.fullmatch(".+".join(parts), context) is not None


def trigger_errors(text: str) -> list[str]:
    """Return what is wrong with the merge_group trigger of one workflow."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if ON_RE.match(line)]
    if len(starts) != 1:
        return ["needs exactly one block-style on: key"]
    block: list[str] = []
    for line in lines[starts[0] + 1 :]:
        if line and line[0] not in " #":
            break
        if line.strip() and not line.lstrip().startswith("#"):
            block.append(line.split(" #", 1)[0].rstrip())
    if "  merge_group:" not in block:
        return ["carries a required check but has no merge_group trigger"]
    errors: list[str] = []
    for line in block[block.index("  merge_group:") + 1 :]:
        if not line.startswith("    "):
            break
        if line.strip() not in TRIGGER_KEYS:
            errors.append(f"merge_group trigger must not set {line.strip()!r}")
    return errors


def base_errors(text: str) -> list[str]:
    """Return steps that run in a merge group with an empty diff base."""
    errors: list[str] = []
    for step in STEP_RE.split(text)[1:]:
        if PULL_REQUEST_ONLY_RE.search(step) or not BASE_RE.search(step):
            continue
        if "github.event.merge_group.base_sha" not in step:
            title = step.splitlines()[0]
            errors.append(f"step {title!r} has no diff base in a merge group")
    return errors


def check(ruleset: str, workflows: dict[str, str]) -> list[str]:
    """Return every violation over the ruleset and the workflow texts."""
    errors: list[str] = []
    carriers: set[str] = set()
    for context in required_contexts(ruleset):
        found = {
            path
            for path, text in workflows.items()
            if any(job_matches(name, context) for name in JOB_NAME_RE.findall(text))
        }
        if not found:
            errors.append(f"no workflow job reports required check {context!r}")
        carriers |= found
    for path in sorted(carriers):
        found_errors = trigger_errors(workflows[path]) + base_errors(workflows[path])
        errors.extend(f"{path}: {error}" for error in found_errors)
    return errors


def good_workflow() -> str:
    """Return a workflow whose required check runs for a merge group."""
    return (
        "'on':\n  pull_request:\n  merge_group: # queue\n"
        "    types: [checks_requested]\n  push:\n    branches: [master]\n\n"
        "jobs:\n  scan:\n    name: Scan (${{ matrix.language }})\n    steps:\n"
        "      - name: On the pull request\n"
        "        if: github.event_name == 'pull_request'\n"
        "        run: lint ${{ github.base_ref }}\n"
        "      - name: Everywhere\n"
        "        run: lint ${{ github.event.merge_group.base_sha || github.event.before }}\n"
    )


def planted_cases(good: str) -> dict[str, tuple[str, str]]:
    """Return workflow texts with the error each must give, empty for none."""
    trigger = "  merge_group: # queue\n    types: [checks_requested]\n"
    return {
        "good": (good, ""),
        "bare trigger": (good.replace(trigger, "  merge_group:\n"), ""),
        "no trigger": (good.replace(trigger, ""), "no merge_group trigger"),
        "commented trigger": (
            good.replace(trigger, "  # merge_group:\n"),
            "no merge_group trigger",
        ),
        "trigger outside on": (
            good.replace(trigger, "") + "env:\n  merge_group:\n",
            "no merge_group trigger",
        ),
        "narrowed trigger": (
            good.replace("types: [checks_requested]", "branches: [other]"),
            "must not set 'branches: [other]'",
        ),
        "inline on": (
            good.replace("'on':", "'on': [push]"),
            "exactly one block-style on: key",
        ),
        "renamed job": (good.replace("Scan (", "Look ("), "no workflow job reports"),
        "push base only": (
            good.replace("github.event.merge_group.base_sha || ", ""),
            "'name: Everywhere' has no diff base",
        ),
        "condition dropped": (
            good.replace("        if: github.event_name == 'pull_request'\n", ""),
            "'name: On the pull request' has no diff base",
        ),
    }


def self_test() -> int:
    """Plant one defect at a time; each must give exactly the named error."""
    ruleset = json.dumps(
        {
            "rules": [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "required_status_checks": [{"context": "Scan (python)"}]
                    },
                }
            ]
        }
    )
    good = good_workflow()
    cases = planted_cases(good)
    failures = 0
    for name, (text, expected) in cases.items():
        if name != "good" and text == good:
            errors = ["planted case did not change the workflow"]
        else:
            errors = check(ruleset, {"scan.yml": text})
        ok = len(errors) == 1 and expected in errors[0] if expected else not errors
        if not ok:
            failures += 1
            print(f"FAIL self-test {name}: want {expected!r}, got {errors}")
    try:
        required_contexts('{"rules": []}')
    except ValueError:
        pass_count = len(cases) - failures + 1
    else:
        failures += 1
        pass_count = len(cases) - failures + 1
        print("FAIL self-test empty ruleset: accepted")
    print(f"check-merge-group: self-test {pass_count}/{len(cases) + 1} passed")
    return 1 if failures else 0


def main() -> int:
    """Run the check or its self-test."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test", action="store_true", help="run the planted cases"
    )
    if parser.parse_args().self_test:
        return self_test()
    ruleset = (ROOT / ".github/rulesets/main.json").read_text(encoding="utf-8")
    workflows = {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((ROOT / ".github/workflows").glob("*.y*ml"))
    }
    errors = check(ruleset, workflows)
    for error in errors:
        print(f"check-merge-group: {error}", file=sys.stderr)
    if not errors:
        print("check-merge-group: every required check runs for a merge group")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
