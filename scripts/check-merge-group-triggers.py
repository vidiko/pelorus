#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Refuse a pull request workflow that a merge queue would not run.

A workflow with the pull_request trigger and no path filter runs on every pull
request, so it also needs the merge_group trigger. pull_request_target is left
out: the audit derives no required check from it. The standards audit reports a
missing trigger only for checks that .github/rulesets/main.json already requires.
Remove this script once the engine audit reports the other workflows as well.

Every line from the top of the file to the end of the triggers must match LINE, a
form that is complete on its own line. No quote, bracket or block text can then
stay open and hide a trigger; any other YAML form fails. Below the triggers, only
the lines at column 0 are read, so that no second trigger key can follow.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

ON_LINE = re.compile(r"""(?:on|'on'|"on"):[ ]*(?:#.*)?""")
TOP_KEY = re.compile(r"""[A-Za-z_][\w-]*:(?:[ ].*)?""")
KEY_LINE = re.compile(r"([a-z][a-z_-]*):(?:[ ]+(.*))?")
SKIPPED = re.compile(r"[ ]*(?:#.*)?")
# Line breaks of some YAML versions that "." matches and split("\n") keeps.
ODD_BREAK = re.compile("[\r\v\f\x1c-\x1e\x85\u2028\u2029]")
KEY = r"[A-Za-z_][\w-]*"
QUOTED = r"""(?:'[^']*'|"[^"\\]*")"""
FLOW_ITEM = rf"(?:{QUOTED}|[A-Za-z_][\w.-]*)"
FLOW = rf"\[{FLOW_ITEM}(?:,[ ]*{FLOW_ITEM})*\]"
WORD_REST = r"(?:[^\s:]|:(?=\S))*"
PLAIN = rf"[A-Za-z0-9$]{WORD_REST}(?:[ ]+[^\s:#]{WORD_REST})*"
VALUE = rf"(?:{QUOTED}|{FLOW}|{PLAIN})"
LINE = re.compile(
    rf"[ ]*(?:(?:-[ ]+)?{KEY}:(?:[ ]+{VALUE})?|-[ ]+{VALUE})(?:[ ]+#.*)?",
    re.ASCII,
)
PATH_ITEM = re.compile(r"""-[ ]+(?:'([^']+)'|"([^"\\]+)")[ ]*(?:#.*)?""")
# A pattern with a fixed first name matches no path that begins with another one,
# so a list of only such patterns always leaves paths out. '.' and '..' are no names.
NAMED = re.compile(r"(?!\.\.?(?:/|$))[\w.-]+(?:/[\w./*-]*)?", re.ASCII)
MERGE_GROUP_BODIES = ([], ["types: [checks_requested]"])

PULL_REQUEST = "  pull_request:\n    types: [opened]\n"
PATHS = "    paths:\n      - 'src/**'\n"
MERGE_GROUP = "  merge_group:\n    types: [checks_requested]\n"
PATHS_OF = "    paths:\n      - '{}'\n"
PUSH_ONLY = "on:\n  push:\nenv: {}\n"
OPEN_TEXT = (
    "on:\n  workflow_dispatch:\n    inputs:\n      x:\n        description: {}\n"
    + PULL_REQUEST
)
OPTIONS = (
    "on:\n"
    + PULL_REQUEST
    + "  workflow_dispatch:\n    inputs:\n      x:\n        options:\n"
)


def path_list(*patterns: str) -> str:
    """Write a pull_request trigger with these path patterns."""
    items = "".join(f"      - '{pattern}'\n" for pattern in patterns)
    return "on:\n" + PULL_REQUEST + "    paths:\n" + items


# (name, trigger block, expected part of the error; None passes)
CASES: tuple[tuple[str, str, str | None], ...] = (
    ("both triggers", "on:\n" + PULL_REQUEST + MERGE_GROUP, None),
    ("quoted on", "'on':\n" + PULL_REQUEST + "  merge_group:\n", None),
    ("path filter", "on:\n" + PULL_REQUEST + PATHS, None),
    ("no pull request", "on:\n  push:\n    branches: [master]\n", None),
    ("new workflow without the trigger", "on:\n" + PULL_REQUEST, "no merge_group"),
    ("bare trigger", "on:\n  pull_request:\n", "no merge_group"),
    (
        "commented trigger",
        "on:\n" + PULL_REQUEST + "  # merge_group:\n",
        "no merge_group",
    ),
    (
        "path filter on push only",
        "on:\n" + PULL_REQUEST + "  push:\n" + PATHS,
        "no merge_group",
    ),
    (
        "filter that matches every path",
        "on:\n" + PULL_REQUEST + "    paths:\n      - 'src/**'\n      - '**'\n",
        "no merge_group",
    ),
    (
        "paths-ignore",
        "on:\n" + PULL_REQUEST + PATHS.replace("paths:", "paths-ignore:"),
        "no merge_group",
    ),
    ("empty paths", "on:\n" + PULL_REQUEST + "    paths:\n", "unsupported paths"),
    (
        "inline paths",
        "on:\n" + PULL_REQUEST + "    paths: ['src/**']\n",
        "unsupported paths",
    ),
    (
        "filtered merge group",
        "on:\n" + PULL_REQUEST + "  merge_group:\n    branches: [other]\n",
        "unsupported merge_group",
    ),
    (
        "wildcards only",
        "on:\n" + PULL_REQUEST + "    paths:\n      - '**/**'\n",
        "no merge_group",
    ),
    ("every file", "on:\n" + PULL_REQUEST + PATHS_OF.format("**/*"), "no merge_group"),
    ("root files only", path_list("*"), "no merge_group"),
    ("root and nested files", path_list("*", "*/**"), "no merge_group"),
    ("wildcard before a name", path_list("src/**", "**.md"), "no merge_group"),
    ("optional first character", path_list("a?**"), "no merge_group"),
    ("character set", path_list("[!a]**", "a**"), "no merge_group"),
    ("fixed names", path_list(".github/*", "docs/**/*.md", "Makefile"), None),
    ("wildcard in the first name", path_list("src*/**"), "no merge_group"),
    ("current directory", path_list("./**"), "no merge_group"),
    ("parent directory", path_list("../**"), "no merge_group"),
    ("letter outside ASCII", path_list("é/**"), "no merge_group"),
    ("name and an exclusion", path_list("src/**", "!src/a"), "no merge_group"),
    (
        "exclusion taken back by a wider pattern",
        path_list("**", "!docs/readme.md", "docs/**"),
        "no merge_group",
    ),
    (
        "every path but one directory",
        "on:\n" + PULL_REQUEST + PATHS_OF.format("**") + "      - '!docs/**'\n",
        "no merge_group",
    ),
    (
        "every path after an exclusion",
        "on:\n" + PULL_REQUEST + PATHS_OF.format("!docs/**") + "      - '**'\n",
        "no merge_group",
    ),
    (
        "exclusion taken back",
        "on:\n"
        + PULL_REQUEST
        + PATHS_OF.format("**")
        + "      - '!docs/**'\n      - 'docs/**'\n",
        "no merge_group",
    ),
    ("second on: below", PUSH_ONLY + "on: pull_request\n", "below the triggers"),
    ("second quoted on: below", PUSH_ONLY + "'on': push\n", "below the triggers"),
    ("second spaced on: below", PUSH_ONLY + "on : push\n", "below the triggers"),
    ("explicit key below", PUSH_ONLY + "? on\n: push\n", "below the triggers"),
    ("merge key below", PUSH_ONLY + "<<: *a\n", "below the triggers"),
    ("second document below", PUSH_ONLY + "---\n", "below the triggers"),
    ("document marker above", "---\non:\n" + PULL_REQUEST, "unsupported line"),
    ("inline triggers", "on: [pull_request]\n", "no block-style"),
    ("list at column 0", "on:\n- pull_request\n- push\n", "unsupported line"),
    ("indented list", "on:\n  - pull_request\n", "unsupported trigger line"),
    (
        "list item at column 0 after an event",
        "on:\n  push:\n- pull_request\n",
        "unsupported line",
    ),
    ("empty trigger block", "on:\n", "no triggers"),
    ("no triggers", "", "no block-style"),
    ("two trigger blocks", "on:\n  push:\non:\n" + PULL_REQUEST, "no block-style"),
    ("event value", "on:\n  pull_request: null\n", "unsupported trigger line"),
    (
        "repeated event",
        "on:\n" + PULL_REQUEST + MERGE_GROUP + "  pull_request:\n",
        "repeated trigger",
    ),
    (
        "uneven indentation",
        "on:\n    push:\n  pull_request:\n",
        "unsupported trigger line",
    ),
    (
        "paths as text",
        "on:\n" + PULL_REQUEST + PATHS.replace("paths:", "paths: src"),
        "unsupported paths form",
    ),
    (
        "unquoted path",
        "on:\n" + PULL_REQUEST + "    paths:\n      - src/*\n",
        "unsupported paths item",
    ),
    ("repeated paths", "on:\n" + PULL_REQUEST + PATHS * 2, "unsupported paths form"),
    (
        "paths below another key",
        "on:\n" + PULL_REQUEST + "    branches:\n      paths:\n        - 'src/**'\n",
        "no merge_group",
    ),
    ("tab", "on:\n  pull_request:\n\tpaths:\n", "unsupported line"),
    ("double-quoted on", '"on":\n' + PULL_REQUEST, "no merge_group"),
    (
        "open double quote",
        OPEN_TEXT.format('"first\nnote: second"'),
        "unsupported line",
    ),
    (
        "open single quote",
        OPEN_TEXT.format("'first\nnote: second'"),
        "unsupported line",
    ),
    (
        "open bracket",
        "on:\n  push:\n    branches: [master,\nrel: ]\n" + PULL_REQUEST,
        "unsupported line",
    ),
    ("block text", OPEN_TEXT.format("|\n          merge_group:"), "unsupported line"),
    (
        "on: inside a quoted name",
        'run-name: "x\non:\n  push:\ny: "\non :\n' + PULL_REQUEST,
        "unsupported line",
    ),
    (
        "quote opened after a list key",
        OPTIONS + '          - a: "first\n  merge_group:\nz: "\n',
        "unsupported line",
    ),
    (
        "quote left open in brackets",
        OPTIONS + "          - ['first]\n  merge_group:\nz: ']\n",
        "unsupported line",
    ),
    (
        "next-line character inside a comment",
        "on:\n  push:\n  # c\x85  pull_request:\n",
        "unsupported line break",
    ),
    (
        "quote opened in key position",
        OPTIONS + '          - "a:\n  merge_group:\n  push: # "\n',
        "unsupported line",
    ),
    (
        "quote opened below a dotted key",
        OPTIONS + "            a.b: 'c:\n  merge_group:\n  push: # '\n",
        "unsupported line",
    ),
    (
        "quote opened after a non-ASCII key",
        OPTIONS + "            \u00e9: 'a: b\n  merge_group:\n  push: # '\n",
        "unsupported line",
    ),
    (
        "quote left open before a number sign",
        OPTIONS + "          - 'a # b\n  merge_group:\n  push: # '\n",
        "unsupported line",
    ),
    (
        "quote opened after a quoted key",
        OPTIONS + "          - 'a': '\n  merge_group:\nz: '\n",
        "unsupported line",
    ),
    (
        "escape in a quote left open before a number sign",
        OPTIONS + '            a: "\\ # b\n  merge_group:\nz: "\n',
        "unsupported line",
    ),
    (
        "wildcards only with a quoted comment",
        "on:\n  pull_request:\n    paths:\n      - '**' # 'a'\n",
        "no merge_group",
    ),
    (
        "carriage return inside a comment",
        "on:\n  push:\n  # c\r  pull_request:\n",
        "unsupported line break",
    ),
    (
        "paragraph separator inside a comment",
        "on:\n  push:\n  # c\u2029  pull_request:\n",
        "unsupported line break",
    ),
    (
        "job named on below inline triggers",
        "on: [pull_request]\nx:\n  on:\n    push:\n",
        "no block-style",
    ),
    ("spaced on", "on :\n" + PULL_REQUEST, "no block-style"),
    ("escaped quote", OPEN_TEXT.format('"a\\"'), "unsupported line"),
    (
        "line break inside a comment",
        "on:\n" + PULL_REQUEST + "  # x\u2028  merge_group:\n",
        "unsupported line break",
    ),
    ("anchor", "on:\n  push: &a\n  pull_request:\n", "unsupported line"),
    (
        "comments and quotes in values",
        "on: # triggers\n"
        + OPEN_TEXT.format("it's \"x\": no#comment ${{ a || 'b' }} # c\"")[4:].replace(
            '"x": ', '"x" '
        )
        + MERGE_GROUP,
        None,
    ),
)


def split_at_on(text: str) -> tuple[list[str], list[str]]:
    """Return the lines above and below the only top-level on: key, no comments."""
    if ODD_BREAK.search(text):
        raise ValueError("unsupported line break character")
    lines = [
        line.rstrip(" ") for line in text.split("\n") if not SKIPPED.fullmatch(line)
    ]
    starts = [i for i, line in enumerate(lines) if ON_LINE.fullmatch(line)]
    if len(starts) != 1:
        raise ValueError("no block-style on: key, or more than one")
    return lines[: starts[0]], lines[starts[0] + 1 :]


def check_rest(lines: list[str]) -> None:
    """Refuse a line at column 0 that could change the triggers again."""
    for line in lines:
        if line[0] != " " and (not TOP_KEY.fullmatch(line) or line.startswith("on:")):
            raise ValueError(f"unsupported line '{line}' below the triggers")


def trigger_lines(text: str) -> list[str]:
    """Return the lines of the triggers; refuse every line LINE does not know."""
    above, below = split_at_on(text)
    for number, line in enumerate(above):
        if not LINE.fullmatch(line) and (number, line) != (0, "---"):
            raise ValueError(f"unsupported line '{line}' before the triggers")
    block: list[str] = []
    for index, line in enumerate(below):
        if TOP_KEY.fullmatch(line):
            check_rest(below[index:])
            break
        if line[0] != " " or not LINE.fullmatch(line):
            raise ValueError(f"unsupported line '{line}' in the triggers")
        block.append(line)
    if not block:
        raise ValueError("no triggers below the on: key")
    return block


def indentation(line: str) -> int:
    """Count the leading spaces of a line."""
    return len(line) - len(line.lstrip(" "))


def read_events(block: list[str]) -> dict[str, list[str]]:
    """Map each event to the lines below it."""
    events: dict[str, list[str]] = {}
    level = indentation(block[0])
    body: list[str] = []
    for line in block:
        if indentation(line) > level:
            body.append(line)
            continue
        key = KEY_LINE.fullmatch(line.strip())
        value = (key.group(2) or "") if key else ""
        if key is None or indentation(line) < level or value[:1] not in ("", "#"):
            raise ValueError(f"unsupported trigger line '{line.strip()}'")
        if key.group(1) in events:
            raise ValueError(f"repeated trigger '{key.group(1)}'")
        body = events[key.group(1)] = []
    return events


def leaves_paths_out(patterns: list[str]) -> bool:
    """Tell whether the patterns are sure to skip some path; in doubt, say no."""
    return all(NAMED.fullmatch(pattern) for pattern in patterns)


def filters_paths(body: list[str]) -> bool:
    """Tell whether pull_request runs only for some paths."""
    level = indentation(body[0]) if body else 0
    starts = [
        i
        for i, line in enumerate(body)
        if indentation(line) <= level and line.strip().startswith("paths:")
    ]
    if not starts:
        return False
    items: list[str] = []
    for line in body[starts[0] + 1 :]:
        if indentation(line) <= level:
            break
        item = PATH_ITEM.fullmatch(line.strip())
        if item is None:
            raise ValueError(f"unsupported paths item '{line.strip()}'")
        items.append(item.group(1) or item.group(2))
    if len(starts) != 1 or body[starts[0]].strip() != "paths:" or not items:
        raise ValueError("unsupported paths form; use one block list")
    return leaves_paths_out(items)


def workflow_error(text: str) -> str | None:
    """Return why a merge queue would miss this workflow, or None."""
    try:
        events = read_events(trigger_lines(text))
        if "pull_request" not in events or filters_paths(events["pull_request"]):
            return None
    except ValueError as err:
        return str(err)
    if "merge_group" not in events:
        return "can run on every pull request but has no merge_group trigger"
    if [line.strip() for line in events["merge_group"]] not in MERGE_GROUP_BODIES:
        return "unsupported merge_group form; use types: [checks_requested]"
    return None


def scan(directory: Path) -> tuple[int, list[str]]:
    """Check every workflow file; return their number and the errors."""
    paths = sorted(p for p in directory.glob("*") if p.suffix in (".yml", ".yaml"))
    errors = []
    for path in paths:
        error = workflow_error(path.read_text(encoding="utf-8"))
        if error is not None:
            errors.append(f"{path.name}: {error}")
    if not paths:
        errors.append(f"{directory}: no workflow files")
    return len(paths), errors


def report(directory: Path) -> int:
    """Print the result for a workflow directory; return the exit code."""
    count, errors = scan(directory)
    for error in errors:
        print(f"merge-group-triggers: {error}", file=sys.stderr)
    if not errors:
        print(f"merge-group-triggers: {count} workflows ok")
    return 1 if errors else 0


def exit_codes(directory: Path) -> tuple[int, int]:
    """Return the exit codes for a bad directory and for the same one repaired."""
    with contextlib.redirect_stderr(io.StringIO()) as errors:
        bad = report(directory)
    for path in directory.iterdir():
        path.write_text("on:\n" + PULL_REQUEST + MERGE_GROUP, encoding="utf-8")
    with contextlib.redirect_stdout(io.StringIO()):
        good = report(directory)
    return (bad if "a.yml: can run on every" in errors.getvalue() else -1), good


def scan_failures() -> int:
    """Check the suffixes scan reads, an empty directory and the exit codes."""
    with tempfile.TemporaryDirectory() as name:
        directory = Path(name)
        empty = scan(directory)
        for file in ("a.yml", "b.yaml", "c.txt"):
            (directory / file).write_text("on:\n" + PULL_REQUEST, encoding="utf-8")
        count, errors = scan(directory)
        codes = exit_codes(directory)
    found = (empty[0], len(empty[1]), count, len(errors), codes)
    if found == (0, 1, 2, 2, (1, 0)):
        return 0
    print(f"FAIL scan: got {found!r}, {errors!r}", file=sys.stderr)
    return 1


def self_test() -> int:
    """Run the planted cases; return the number of failures."""
    failures = 0
    for name, block, wanted in CASES:
        error = workflow_error("name: x\n" + block + "jobs:\n  a:\n    steps: []\n")
        good = error is None if wanted is None else wanted in (error or "")
        if not good:
            failures += 1
            print(f"FAIL {name}: wanted {wanted!r}, got {error!r}", file=sys.stderr)
    failures += scan_failures()
    print(f"merge-group-triggers self-test: {len(CASES) + 1} cases, {failures} failed")
    return failures


def main() -> int:
    """Run the self-test or check the workflows of this repository."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="run planted cases")
    if parser.parse_args().self_test:
        return 1 if self_test() else 0
    return report(WORKFLOWS)


if __name__ == "__main__":
    sys.exit(main())
