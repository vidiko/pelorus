#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check that every required check also runs for a merge group.

A merge queue waits for each required check on the merge group's own ref. A
workflow without the merge_group trigger never reports there, so the group
stalls. A job that a condition skips reports success without doing its work.
The required names come from .github/rulesets/main.json.

The workflows are read as text in the one layout this repository uses. Job
keys, step conditions, expressions and GITHUB_ variables are allow-lists:
anything not listed is refused, so a new form has to be judged and added here.
Scripts and composite actions that a step calls are not read, and a pass does
not show that GitHub ran the checks.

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
JOB_RE = re.compile(r"^  (?=[^\s#])", re.MULTILINE)
JOB_KEY_RE = re.compile(r"^    ([^\s#][^:]*):", re.MULTILINE)
JOB_NAME_RE = re.compile(r"^    name:[ ]+(.+?)[ ]*$", re.MULTILINE)
STEP_RE = re.compile(r"^      - ", re.MULTILINE)
IF_RE = re.compile(r"^[ ]{8}['\"]?if['\"]?[ ]*:(.*(?:\n[ ]{9,}.*)*)\n?", re.MULTILINE)
MATRIX_RE = re.compile(r"\$\{\{ matrix\.(\w+) \}\}")
TRIGGER_KEYS = frozenset({"types: [checks_requested]"})
# Not listed on purpose: if and needs (a skipped job reports success), uses.
JOB_KEYS = frozenset(
    "name runs-on timeout-minutes permissions strategy defaults env container steps".split()
)
DRAFT = "github.event.pull_request.draft"
# Conditions that hold in a merge group.
RUNS = frozenset(
    {
        f"{DRAFT} != true",
        "github.event_name == 'merge_group'",
        "github.event_name == 'pull_request' || github.event_name == 'merge_group'",
    }
)
# Steps of one matrix leg, by name.
LEG_STEPS = dict.fromkeys(
    (
        "Install toolchain",
        "Configure libpelorus (pre-init to exclude probe files from CodeQL DB)",
        "Build libpelorus (manual build mode for c-cpp)",
    ),
    f"{DRAFT} != true && matrix.language == 'c-cpp'",
)
# Steps a merge group skips on purpose, by name, with their condition.
SKIPS = {
    "Stop on a draft pull request": f"{DRAFT} == true",
    "Changelog render owed at most 24 h": (
        "github.event_name != 'pull_request' && (github.ref == format('refs/heads/{0}',"
        " github.event.repository.default_branch) || startsWith(github.ref, 'refs/tags/'))"
    ),
} | dict.fromkeys(
    (
        "Changelog staleness check self-test",
        "Changelog render pull request opener self-test",
        "Changelog render owed at most 20 h on pull requests",
        "Co-change rules hold over the pull request",
        "Enforce commit message policy (Conventional Commits, HISS-14 Migration footer)",
        "Verify DCO sign-off on every pull request commit",
    ),
    "github.event_name == 'pull_request'",
)
EXPRESSION_RE = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
VARIABLE_RE = re.compile(r"\bGITHUB_\w+")
# Expressions and runner variables that have a usable value in a merge group.
BASES = (
    "github.event.merge_group.base_sha || format('origin/{0}', github.base_ref)",
    "github.event_name == 'pull_request' && format('origin/{0}', github.base_ref)"
    " || github.event.merge_group.base_sha || github.event.before",
)
VALUES = frozenset(BASES) | {
    "env.GO_VERSION",
    "github.token",
    "matrix.build-mode",
    "matrix.cc",
    "matrix.language",
    "runner.temp",
    "steps.floor-py.outputs.python-path",
    "steps.floor-py-scripts.outputs.python-path",
}
VARIABLES = frozenset(
    "GITHUB_ENV GITHUB_PATH GITHUB_RUN_ATTEMPT GITHUB_RUN_ID"
    " GITHUB_STEP_SUMMARY GITHUB_WORKSPACE".split()
)
# Concurrency groups: the ref and the run id are unique per merge group.
HEADER_VALUES = frozenset(
    {
        "github.event.number || github.run_id",
        "github.event_name == 'pull_request'",
        "github.ref",
        "github.workflow",
    }
)
# This step checks every file when its base is empty.
STEP_VALUES = {
    "Verify public Markdown": frozenset({"github.event.pull_request.base.sha"})
}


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


def split_jobs(text: str) -> tuple[str, list[str]]:
    """Return the text before the jobs and each job, without comment lines."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    header, _, jobs = ("\n".join(lines) + "\n").partition("\njobs:\n")
    return header, JOB_RE.split(jobs)[1:]


def job_contexts(job: str) -> list[str]:
    """Return the check names one job reports, one per matrix leg."""
    name = JOB_NAME_RE.search(job)
    if name is None:
        return []
    keys = MATRIX_RE.findall(name[1])
    if not keys:
        return [name[1]]
    if len(keys) != 1 or not re.search(r"^        include:$", job, re.MULTILINE):
        return []
    leg = re.compile(rf"^          (?:- |  ){keys[0]}: ([\w-]+)$", re.MULTILINE)
    return [MATRIX_RE.sub(value, name[1]) for value in leg.findall(job)]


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


def value_errors(where: str, text: str, allowed: frozenset[str]) -> list[str]:
    """Return expressions and runner variables not listed for a merge group."""
    expressions = {found.strip() for found in EXPRESSION_RE.findall(text)}
    variables = set(VARIABLE_RE.findall(EXPRESSION_RE.sub("", text)))
    unknown = sorted(expressions - allowed) + sorted(variables - VARIABLES)
    return [
        f"{where} reads {value!r}, not listed for a merge group" for value in unknown
    ]


def step_errors(step: str) -> list[str]:
    """Return why one step would not do its work in a merge group."""
    title = step.splitlines()[0]
    where = f"step {title!r}"
    if not re.match(r"(?:name|uses): \S", title):
        return [f"{where} must start with name or uses"]
    name = title.removeprefix("name: ")
    conditions = [" ".join(found.split()) for found in IF_RE.findall(step)]
    if conditions and conditions == [SKIPS.get(name)]:
        return []
    errors = [
        f"{where} has a condition not known to hold in a merge group: {condition}"
        for condition in conditions
        if condition not in RUNS and condition != LEG_STEPS.get(name)
    ]
    allowed = VALUES | STEP_VALUES.get(name, frozenset())
    return errors + value_errors(where, IF_RE.sub("", step), allowed)


def job_errors(job: str) -> list[str]:
    """Return why one job would not do its work in a merge group."""
    title = job.splitlines()[0].rstrip(":")
    head, *steps = STEP_RE.split(job)
    errors = [
        f"job {title!r} must not set {key!r}"
        for key in JOB_KEY_RE.findall(job)
        if key not in JOB_KEYS
    ]
    if not steps:
        errors.append(f"job {title!r} has no readable steps")
    errors += value_errors(f"job {title!r}", head, VALUES)
    return errors + [error for step in steps for error in step_errors(step)]


def check(ruleset: str, workflows: dict[str, str]) -> list[str]:
    """Return every violation over the ruleset and the workflow texts."""
    required = required_contexts(ruleset)
    reported: list[str] = []
    errors: list[str] = []
    for path, text in sorted(workflows.items()):
        header, jobs = split_jobs(text)
        carriers = []
        for job in jobs:
            found = [name for name in job_contexts(job) if name in required]
            reported += found
            carriers += [job] if found else []
        if not carriers:
            continue
        found_errors = trigger_errors(text)
        found_errors += value_errors("workflow header", header, HEADER_VALUES)
        found_errors += [error for job in carriers for error in job_errors(job)]
        errors += [f"{path}: {error}" for error in found_errors]
    for context in required:
        if (count := reported.count(context)) != 1:
            errors.append(f"{count} workflow jobs report required check {context!r}")
    return errors


def good_workflow() -> str:
    """Return a workflow whose required check runs for a merge group."""
    return (
        "'on':\n  pull_request:\n  merge_group: # queue\n"
        "    types: [checks_requested]\n  push:\n    branches: [master]\n\n"
        "jobs:\n  scan:\n    name: Scan (${{ matrix.language }})\n"
        "    strategy:\n      matrix:\n        include:\n"
        "          - language: python\n          - language: actions\n"
        "    steps:\n"
        "      - uses: actions/checkout@v7\n"
        f"        if: {DRAFT} != true\n"
        "      - name: Co-change rules hold over the pull request\n"
        "        if: github.event_name == 'pull_request'\n"
        "        run: lint ${{ github.base_ref }}\n"
        "      - name: Everywhere\n"
        "        env:\n"
        f"          BASE: ${{{{ {BASES[0]} }}}}\n"
        '        run: lint "$BASE"\n'
        "  other:\n    name: Not required\n    if: github.event_name == 'push'\n"
        "    steps:\n      - run: lint ${{ github.event.before }}\n"
    )


def trigger_cases(good: str) -> dict[str, tuple[str, str]]:
    """Return trigger defects with the error each must give, empty for none."""
    trigger = "  merge_group: # queue\n    types: [checks_requested]\n"
    missing = "no merge_group trigger"
    return {
        "good": (good, ""),
        "bare trigger": (good.replace(trigger, "  merge_group:\n"), ""),
        "no trigger": (good.replace(trigger, ""), missing),
        "commented trigger": (good.replace(trigger, "  # merge_group:\n"), missing),
        "trigger outside on": (
            good.replace(trigger, "").replace("jobs:", "env:\n  merge_group:\n\njobs:"),
            missing,
        ),
        "narrowed trigger": (
            good.replace("types: [checks_requested]", "branches: [other]"),
            "must not set 'branches: [other]'",
        ),
        "inline on": (
            good.replace("'on':", "'on': [push]"),
            "exactly one block-style on: key",
        ),
    }


def job_cases(good: str) -> dict[str, tuple[str, str]]:
    """Return job defects with the error each must give."""
    steps = "    steps:\n      - uses"
    twin = "  twin:\n    name: Scan (actions)\n    steps:\n      - name: No work\n"
    return {
        "renamed leg": (
            good.replace("- language: actions", "- language: action"),
            "0 workflow jobs report required check 'Scan (actions)'",
        ),
        "removed leg": (
            good.replace("          - language: actions\n", ""),
            "0 workflow jobs report required check 'Scan (actions)'",
        ),
        "commented leg": (
            good.replace("- language: actions", "# - language: actions"),
            "0 workflow jobs report required check 'Scan (actions)'",
        ),
        "second job of the same name": (good + twin, "2 workflow jobs report"),
        "skipped job": (
            good.replace(steps, "    if: false\n" + steps),
            "job 'scan' must not set 'if'",
        ),
        "job behind another job": (
            good.replace(steps, "    needs: other\n" + steps),
            "job 'scan' must not set 'needs'",
        ),
        "base in the job environment": (
            good.replace(steps, "    env:\n      B: ${{ github.base_ref }}\n" + steps),
            "job 'scan' reads 'github.base_ref'",
        ),
        "base in the workflow environment": (
            good.replace("jobs:", "env:\n  B: ${{ github.head_ref }}\n\njobs:"),
            "workflow header reads 'github.head_ref'",
        ),
    }


def step_cases(good: str) -> dict[str, tuple[str, str]]:
    """Return step defects with the error each must give."""
    draft = f"        if: {DRAFT} != true\n"
    everywhere = "      - name: Everywhere\n"
    unknown = "'name: Everywhere' has a condition not known to hold"
    return {
        "skipped step": (
            good.replace(
                everywhere,
                everywhere + "        if: github.event_name == 'pull_request'\n",
            ),
            unknown,
        ),
        "quoted condition key": (
            good.replace(everywhere, everywhere + "        'if': false\n"),
            unknown,
        ),
        "condition on two lines": (
            good.replace(draft, draft + "          && github.event_name == 'push'\n"),
            "has a condition not known to hold",
        ),
        "condition first": (
            good.replace(everywhere, "      - if: false\n        name: Everywhere\n"),
            "must start with name or uses",
        ),
        "leg condition on another step": (
            good.replace(
                everywhere,
                everywhere
                + f"        if: {DRAFT} != true && matrix.language == 'c-cpp'\n",
            ),
            unknown,
        ),
        "condition dropped": (
            good.replace("        if: github.event_name == 'pull_request'\n", ""),
            "'name: Co-change rules hold over the pull request' reads 'github.base_ref'",
        ),
    }


def value_cases(good: str) -> dict[str, tuple[str, str]]:
    """Return values a merge group lacks with the error each must give."""
    base = "'name: Everywhere' reads "
    return {
        "push base": (
            good.replace(BASES[0], "github.event.before"),
            base + "'github.event.before'",
        ),
        "pull request base": (
            good.replace(BASES[0], "github.event.pull_request.base.sha"),
            base + "'github.event.pull_request.base.sha'",
        ),
        "misspelled base": (
            good.replace(BASES[0], "github.event.merge_group.basesha"),
            base + "'github.event.merge_group.basesha'",
        ),
        "push commit": (
            good.replace(BASES[0], "github.event.head_commit.id"),
            base + "'github.event.head_commit.id'",
        ),
        "bracket form": (
            good.replace(BASES[0], "github['base_ref']"),
            base + "\"github['base_ref']\"",
        ),
        "base named in a comment": (
            good.replace(
                f"{BASES[0]} }}}}",
                "github.base_ref }} # github.event.merge_group.base_sha",
            ),
            base + "'github.base_ref'",
        ),
        "base from the runner": (
            good.replace('"$BASE"', '"${GITHUB_BASE_REF}"'),
            base + "'GITHUB_BASE_REF'",
        ),
        "exit by event name": (
            good.replace('lint "$BASE"', '[ "$GITHUB_EVENT_NAME" = push ] || exit 0'),
            base + "'GITHUB_EVENT_NAME'",
        ),
        "exit by ref": (
            good.replace('lint "$BASE"', '[ "$GITHUB_REF" = refs/heads/x ] || exit 0'),
            base + "'GITHUB_REF'",
        ),
    }


def planted_ruleset() -> str:
    """Return a ruleset that requires both legs of the planted workflow."""
    contexts = [{"context": "Scan (python)"}, {"context": "Scan (actions)"}]
    parameters = {"required_status_checks": contexts}
    rule = {"type": "required_status_checks", "parameters": parameters}
    return json.dumps({"rules": [rule]})


def refuses_empty_ruleset() -> bool:
    """Tell whether a ruleset without required checks is refused."""
    try:
        required_contexts('{"rules": []}')
    except ValueError:
        return True
    return False


def self_test() -> int:
    """Plant one defect at a time; each must give exactly the named error."""
    good = good_workflow()
    cases = trigger_cases(good) | job_cases(good) | step_cases(good) | value_cases(good)
    failures = 0
    for name, (text, expected) in cases.items():
        if name != "good" and text == good:
            errors = ["planted case did not change the workflow"]
        else:
            errors = check(planted_ruleset(), {"scan.yml": text})
        ok = len(errors) == 1 and expected in errors[0] if expected else not errors
        if not ok:
            failures += 1
            print(f"FAIL self-test {name}: want {expected!r}, got {errors}")
    if not refuses_empty_ruleset():
        failures += 1
        print("FAIL self-test empty ruleset: accepted")
    total = len(cases) + 1
    print(f"check-merge-group: self-test {total - failures}/{total} passed")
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
        print("check-merge-group: triggers, jobs, conditions and values are all listed")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
