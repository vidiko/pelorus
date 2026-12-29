#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Planted-defect recall for the pipe-into-grep-q Semgrep rule.

Checks that `pelorus-shell-pipe-into-grep-q` in `.semgrep.yml`:
(a) reports grep -q behind a pipe in every spelling the planted script holds,
    and leaves grep on a file, a here-string, `||`, grep -c, a comment
    and a -q that is a search text alone;
(b) reports ffmpeg-patches/test/grain-score-smoke.sh once when its psnr
    lookup goes back to awk piped into grep -qx;
(c) finds nothing in the real tree, and the scan did read that script.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile

# python3 -I drops the script directory from sys.path: load the sibling by path.
_SPEC = importlib.util.spec_from_file_location(
    "semgrep_harness", pathlib.Path(__file__).with_name("semgrep_harness.py")
)
semgrep_harness = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(semgrep_harness)
ScanError = semgrep_harness.ScanError
run_semgrep = semgrep_harness.run_semgrep

ROOT = pathlib.Path(__file__).resolve().parent.parent
RULE_FILE = ROOT / ".semgrep.yml"
SMOKE_REL = "ffmpeg-patches/test/grain-score-smoke.sh"
RULE_ID = "pelorus-shell-pipe-into-grep-q"

# A reported finding starts on the line of its pipe; `# hit` marks that line.
PLANTED_SH = r"""#!/bin/bash
set -euo pipefail
awk '{print $2}' list.txt | grep -qx psnr  # hit
printf '%s\n' "$out" | grep -Eqx '[0-9a-f]{40}'  # hit
printf '%s\n' "$out" | command grep -i -q nonfree  # hit
printf '%s\n' "$out" | grep -e "a|b" -q  # hit
printf '%s\n' "$out" | grep --quiet Lesser  # hit
printf '%s\n' "$out" |& egrep --silent Lesser  # hit
grep deviceType list.txt |  # hit
    grep -qv CPU
grep deviceType list.txt | \
    grep -qv CPU  # second line of the finding above
grep -q psnr list.txt
grep -qx psnr <<<"$out"
false || grep -q psnr list.txt
awk '{print $2}' list.txt | grep -c psnr
awk '{print $2}' list.txt | grep -v -- psnr
awk '{print $2}' list.txt | sort; grep -q psnr list.txt
printf '%s\n' x | grep '-q' x  # hit
printf '%s\n' x | grep "--quiet" x  # hit
printf '%s\n' x | grep -m 1 -q x  # hit
printf '%s\n' x | grep x >/dev/null 2>&1 -q  # hit
printf '%s\n' x | LC_ALL=C grep -q x  # hit
printf '%s\n' x | /usr/bin/grep -q x  # hit
printf '%s\n' x | \grep -q x  # hit
printf '%s\n' x | sudo grep -q x  # hit
printf '%s\n' x | ! grep -q x  # hit
printf '%s\n' x | { grep -q x; }  # hit
printf '%s\n' x | (grep -q x)  # hit
printf '%s\n' -q | grep -- -q
printf '%s\n' -q | grep -e -q
printf '%s\n' q | grep -eq
printf '%s\n' -q | grep --regexp -q
  # an old line: printf x | grep -q x
case $x in a|grep) y -q ;; esac
printf '%s\n' x | grep $(cat pattern.txt) -q  # hit
printf '%s\n' x | grep -e $(cat pattern.txt) -q  # hit
printf '%s\n' x | grep x>/dev/null -q  # hit
printf '%s\n' x | exec grep -q x  # hit
printf '%s\n' x | env -i grep -q x  # hit
printf '%s\n' x | timeout -k 1 5 grep -q x  # hit
printf '%s\n' x | stdbuf -o0 grep -q x  # hit
printf '%s\n' x | time -p grep -q x  # hit
printf '%s\n' x | nice -n 5 grep -q x  # hit
printf '%s\n' x | timeout "$LIMIT" grep -q x  # hit
printf '%s\n' x | timeout ${LIMIT}s grep -q x  # hit
printf '%s\n' x | timeout infinity grep -q x  # hit
printf '%s\n' x | env $BIN/grep -q x  # hit
printf '%s\n' "a # b" | grep -q b  # hit
printf '%s\n' 'a # b' | grep -q b  # hit
echo `echo a # b` | grep -q a  # hit
echo $# | grep -q 1  # hit
echo ${x:-no #} | grep -q no  # hit
echo ${x/ #/z} | grep -q z  # hit
echo a\ #b | grep -q b  # hit
case $x in *\ #*) printf x | grep -q x ;; esac  # hit
printf '%s\n' x | grep '#' -q  # hit
printf '%s\n' x | grep -c x # use -q only with a file
grep -c x list.txt # not: cat list.txt | grep -q x
"""
CONTINUED_LINE = 11


def expected_lines() -> list[int]:
    """Lines marked `# hit`, plus the pipe before the backslash continuation."""
    marked = [n for n, line in enumerate(PLANTED_SH.splitlines(), 1) if "# hit" in line]
    return sorted([*marked, CONTINUED_LINE])


def rule_results(data: dict) -> list[dict]:
    """Findings of RULE_ID only."""
    return [
        r for r in data.get("results", []) if r.get("check_id", "").endswith(RULE_ID)
    ]


def make_tree(tree: pathlib.Path, source: str) -> pathlib.Path:
    """Write source as the grain score smoke of a small tree that keeps test/."""
    target = tree / SMOKE_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    (tree / ".semgrepignore").write_text("build*/\n", encoding="utf-8")
    target.write_text(source, encoding="utf-8")
    return tree


def step_planted_cases(semgrep_bin: str, tmp: pathlib.Path) -> str | None:
    """(a) Every planted case hits or stays quiet as expected."""
    tree = make_tree(tmp / "planted", PLANTED_SH)
    data = run_semgrep(semgrep_bin, tree, RULE_FILE, 1, tmp / "cfg", hermetic=True)
    lines = sorted(r["start"]["line"] for r in rule_results(data))
    if lines != expected_lines():
        return f"step (a): expected hits on lines {expected_lines()}, got {lines}"
    return None


def step_planted_revert(semgrep_bin: str, tmp: pathlib.Path) -> str | None:
    """(b) The old psnr lookup in the grain score smoke is one finding."""
    needle = 'pel_listed psnr "$PEL_OUT/filters.txt"'
    source = (ROOT / SMOKE_REL).read_text(encoding="utf-8")
    if source.count(needle) != 1:
        return f"step (b): needle '{needle}' not exactly once in {SMOKE_REL}"
    planted = source.replace(
        needle, 'awk \'{print $2}\' "$PEL_OUT/filters.txt" | grep -qx "psnr"'
    )
    tree = make_tree(tmp / "revert", planted)
    data = run_semgrep(semgrep_bin, tree, RULE_FILE, 1, tmp / "cfg", hermetic=True)
    results = rule_results(data)
    if len(results) != 1:
        return f"step (b): expected exactly 1 finding, got {len(results)}"
    return None


def step_real_tree(semgrep_bin: str, tmp: pathlib.Path) -> str | None:
    """(c) The real tree is clean, and the scan did read the smoke."""
    data = run_semgrep(semgrep_bin, ROOT, RULE_FILE, 0, tmp / "cfg", hermetic=False)
    scanned = data.get("paths", {}).get("scanned", [])
    results = rule_results(data)
    if not any(p.endswith(SMOKE_REL) for p in scanned):
        return f"step (c): the real-tree scan did not read {SMOKE_REL}"
    if results:
        return f"step (c): real tree has {len(results)} findings: {results}"
    return None


def main() -> int:
    """Run steps (a) to (c); exit 77 (skip) when semgrep is not installed."""
    semgrep_bin = semgrep_harness.resolve_executable("semgrep")
    if not semgrep_bin:
        print("SKIP: semgrep not found")
        return 77
    with tempfile.TemporaryDirectory() as td:
        tmp = pathlib.Path(td)
        (tmp / "cfg").mkdir()
        try:
            for step in (step_planted_cases, step_planted_revert, step_real_tree):
                problem = step(semgrep_bin, tmp)
                if problem:
                    sys.stderr.write(problem + "\n")
                    return 1
        except ScanError as err:
            sys.stderr.write(f"{err}\n")
            return 1
    print("semgrep pipe into grep -q: planted cases, planted revert and real tree ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
