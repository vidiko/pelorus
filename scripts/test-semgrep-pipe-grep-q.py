#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Planted-defect recall for the two pipe-into-grep-q Semgrep rules.

Checks that `pelorus-shell-pipe-into-grep-q` (regex) and
`pelorus-shell-pipe-into-grep-q-parsed` (bash parser) in `.semgrep.yml` together:
(a) reports grep -q behind a pipe in every spelling the planted script holds,
    and leaves grep on a file, a here-string, `||`, grep -c, a comment
    and a -q that is a search text alone; a `# known miss` line is a pipe
    neither rule finds, listed so that a change there is noticed. Each script
    names the rule that has to find all its hits alone, so that one rule cannot
    cover a defect in the other;
(b) reports ffmpeg-patches/test/grain-score-smoke.sh once when its psnr
    lookup goes back to awk piped into grep -qx;
(c) finds nothing in the real tree, and the scan did read that script.

Without Semgrep, and so without its bash parser, the test ends with 77. That
fails the `semgrep` CI job; only a Meson lane without Semgrep skips (ADR-0270).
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
REGEX_RULE = "pelorus-shell-pipe-into-grep-q"
PARSED_RULE = "pelorus-shell-pipe-into-grep-q-parsed"
RULE_IDS = (REGEX_RULE, PARSED_RULE)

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
# an unindented old line: printf x | grep -q x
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
echo `echo a # b` | grep -q a  # known miss
printf '%s\n' "a # b" | grep b >/dev/null -q  # known miss on 1.182.1
printf '%s\n' x | chrt -f 1 grep -q x  # known miss
printf '%s\n' x | eval grep -q x  # known miss
printf '%s\n' x | bash -c 'grep -q x'  # known miss
printf '%s\n' x | reads_a_match  # known miss, a function that runs grep -q
printf '%s\n' x | { read -r head; grep -q x; }  # known miss
printf '%s\n' x | if grep -q x; then echo y; fi  # known miss
printf '%s\n' x | while grep -q x; do echo y; done  # known miss
printf '%s\n' x | case $y in *) grep -q x ;; esac  # known miss
printf '%s\n' x | "$GREP" -q x  # known miss
printf '%s\n' x | grep $opts x  # known miss
printf '%s\n' x | grep -"q" x  # known miss
printf '%s\n' x | tee >(grep -q x)  # known miss
printf '%s\n' x | echo "$(grep -q x)"  # known miss
cat <<EOF |  # known miss
x
EOF
    grep -q x
printf '%s\n' x | rg -q x  # known miss
bash -c 'echo "a # b" | grep -q b'  # known miss
ssh host "printf '%s' 'a # b' | grep -q b"  # known miss
trap 'echo "a # b" | grep -q b' EXIT  # known miss
eval 'echo "a # b" | grep -q b'  # known miss
cat >ci.sh <<'EOF'
echo "a # b" | grep -q b  # known miss
EOF
echo $# | grep -q 1  # hit
echo a\ #b | grep -q b  # hit
case $x in *\ #*) printf x | grep -q x ;; esac  # hit
printf '%s\n' x | grep '#' -q  # hit
printf '%s\n' x | grep -c x # use -q only with a file
grep -c x list.txt # not: cat list.txt | grep -q x
printf '%s\n' x # note "example" | grep -q x
printf '%s\n' x # don't | grep -q x
printf '%s\n' x # ${y} | grep -q x
printf '%s\n' x;# `y` | grep -q x
echo $((16#ff)) | grep -q 255  # hit
printf '%s\n' x | grep "-e a -- b" x "-ea -- b" -q  # hit
printf '%s\n' -q | grep "a b" "-e a b" '-e' -q
"""

# The bash parser has to find the hits below. They stand in a file of their own:
# Semgrep 1.182.1 may skip what follows a line it cannot parse, and PLANTED_SH
# holds such lines.
PARSED_SH = r"""#!/bin/bash
printf '%s\n' "a # b" | grep -q b  # hit
printf '%s\n' 'a # b' | grep -q b  # hit
echo ${x:-no #} | grep -q no  # hit
echo ${x/ #/z} | grep -q z  # hit
echo "see # $(printf x | grep -q x && echo y)"  # hit
printf '%s\n' x | grep -qF"$pat"  # hit
printf '%s\n' x | timeout -s KILL 5 grep -q x  # hit
printf '%s\n' x | sudo -u root grep -q x  # hit
printf '%s\n' x | ! nohup grep -q x  # hit
printf '%s\n' x | { setsid grep -q x; }  # hit
printf '%s\n' x | (grep -q x)  # hit
printf '%s\n' x | { grep -q x; }  # hit
printf '%s\n' x | ! grep -q x  # hit
printf '%s\n' x | command grep -q x  # hit
printf '%s\n' x | exec grep -q x  # hit
printf '%s\n' x | env -i grep -q x  # hit
printf '%s\n' x | doas grep -q x  # hit
printf '%s\n' x | time grep -q x  # hit
printf '%s\n' x | nice -n 5 grep -q x  # hit
printf '%s\n' x | ionice -c 3 grep -q x  # hit
printf '%s\n' x | stdbuf -o0 grep -q x  # hit
printf '%s\n' x | /usr/bin/sudo grep -q x  # hit
printf '%s\n' x | \sudo grep -q x  # hit
printf '%s\n' x | grep -f <(cat pattern.txt) -q  # hit
printf '%s\n' x | /usr/bin/grep -q x  # hit
printf '%s\n' x | \grep -q x  # hit
printf '%s\n' x | egrep --quiet x  # hit
printf '%s\n' x | grep --silent x  # hit
printf '%s\n' x | sudo xargs grep -q x  # known false report
printf '%s\n' -q | grep -- -q
printf '%s\n' -q | grep -e -q
printf '%s\n' x | env -u FOO grep -- -q
printf '%s\n' -q | ! grep -- -q
printf '%s\n' -q | ! grep -e -q
printf '%s\n' -q | { grep -- -q; }
printf '%s\n' -q | { grep -e -q; }
printf '%s\n' -q | (grep -- -q)
printf '%s\n' -q | (grep -e -q)
printf '%s\n' -q | command grep -- -q
printf '%s\n' -q | command grep -e -q
printf '%s\n' -q | ! command grep -- -q
printf '%s\n' -q | ! command grep -e -q
printf '%s\n' -q | { command grep -- -q; }
printf '%s\n' -q | { command grep -e -q; }
printf '%s\n' -q | (command grep -- -q)
printf '%s\n' -q | (command grep -e -q)
printf '%s\n' 'a # b' | grep -q -- -q  # hit
printf '%s\n' 'a # b' | grep -q -e -q  # hit
printf '%s\n' 'a # b' | grep -i b -q  # hit
printf '%s\n' 'a # b' | ! grep -q -- -q  # hit
printf '%s\n' 'a # b' | ! grep -q -e -q  # hit
printf '%s\n' 'a # b' | ! grep -i b -q  # hit
printf '%s\n' 'a # b' | { grep -q -- -q; }  # hit
printf '%s\n' 'a # b' | { grep -q -e -q; }  # hit
printf '%s\n' 'a # b' | { grep -i b -q; }  # hit
printf '%s\n' 'a # b' | (grep -q -- -q)  # hit
printf '%s\n' 'a # b' | (grep -q -e -q)  # hit
printf '%s\n' 'a # b' | (grep -i b -q)  # hit
printf '%s\n' 'a # b' | command grep -q -- -q  # hit
printf '%s\n' 'a # b' | command grep -q -e -q  # hit
printf '%s\n' 'a # b' | command grep -i b -q  # hit
printf '%s\n' 'a # b' | ! command grep -q -- -q  # hit
printf '%s\n' 'a # b' | ! command grep -q -e -q  # hit
printf '%s\n' 'a # b' | ! command grep -i b -q  # hit
printf '%s\n' 'a # b' | { command grep -q -- -q; }  # hit
printf '%s\n' 'a # b' | { command grep -q -e -q; }  # hit
printf '%s\n' 'a # b' | { command grep -i b -q; }  # hit
printf '%s\n' 'a # b' | (command grep -q -- -q)  # hit
printf '%s\n' 'a # b' | (command grep -q -e -q)  # hit
printf '%s\n' 'a # b' | (command grep -i b -q)  # hit
printf '%s\n' 'a # b' | grep -e -e -q  # hit
printf '%s\n' 'a # b' | grep -e -- -q  # hit
printf '%s\n' 'a # b' | grep "a -- b" -q  # hit
printf '%s\n' 'a # b' | grep "b -e" -q  # hit
printf '%s\n' 'a # b' | grep -e $(a "$(b)") -q  # hit
printf '%s\n' 'a # b' | grep "a b" -i "c -- d" -q  # hit
printf '%s\n' 'a # b' | grep "-e" -- -q  # hit
printf '%s\n' 'a # b' | sudo grep "a -- b" -q  # hit
printf '%s\n' 'a # b' | grep -i b -q -- -q  # hit
printf '%s\n' 'a # b' | ! grep "a -- b" -q  # hit
printf '%s\n' 'a # b' | { grep "a -- b" -q; }  # hit
printf '%s\n' 'a # b' | (grep "a -- b" -q)  # hit
printf '%s\n' 'a # b' | ! sudo grep "a -- b" -q  # hit
printf '%s\n' 'a # b' | { sudo grep "a -- b" -q; }  # hit
printf '%s\n' 'a # b' | (sudo grep "a -- b" -q)  # hit
printf '%s\n' 'a # b' | grep -i a" -- "b -q  # hit
printf '%s\n' 'a # b' | grep -e a" -- "b -q  # hit
printf '%s\n' 'a # b' | grep -i 'a -- b' -q  # hit
printf '%s\n' 'a # b' | grep a" -- "b -q  # hit
printf '%s\n' 'a # b' | grep "-e a -- b" -i -q  # hit
printf '%s\n' 'a # b' | grep "-e a -- b" list.txt -q  # hit
printf '%s\n' 'a # b' | grep "--regexp=a -- b" -i -q  # hit
printf '%s\n' 'a # b' | grep "-e a -- b" "c d" -q  # hit
printf '%s\n' 'a # b' | sudo grep "-e a -- b" -i -q  # hit
printf '%s\n' x | grep "-e a -- b" -i -q  # hit
printf '%s\n' x | grep '-e a -- b' -i -q  # hit
printf '%s\n' x | grep -i "-e a -- b" -q  # hit
printf '%s\n' x | grep '-e a -- b' -q  # hit
printf '%s\n' x | grep "-e a -- \"b" -i -q  # hit
printf '%s\n' x | grep "-e a -- b" \" -q  # hit
printf '%s\n' x | grep "-e a -- b" '"' -q  # hit
printf '%s\n' x | grep "-e a -- b" 'x"y' -q  # hit
printf '%s\n' x | grep "-e it's -- b" -i -q  # hit
printf '%s\n' x | grep "-e a -- b" x "c d" y -q  # hit
printf '%s\n' 'a # b' | grep a" -- "b -i -q  # known miss
printf '%s\n' 'a # b' | grep "-e a -- b" x "c d" -q  # known miss
printf '%s\n' 'a # b' | grep "-e a -- b" x "-ea -- b" -q  # known miss
printf '%s\n' 'a # b' | grep "-e a -- b" x "c d" "e f" -q  # known miss
printf '%s\n' 'a # b' | grep "a " "b -- c" -q  # known miss
printf '%s\n' 'a # b' | grep a" b" "b -e" -q  # known miss
printf '%s\n' -q | grep "a b" -- -q
printf '%s\n' -q | grep "-i" -- -q
printf '%s\n' -q | grep a " b" -- -q
printf '%s\n' -q | grep "--" x -q
printf '%s\n' -q | grep "a b" "c d" -e -q
printf '%s\n' -q | grep "--" -q
printf '%s\n' -q | grep -i '-e' -q
printf '%s\n' -q | grep -m 1 -- b -q
printf '%s\n' -q | grep $(cat pattern.txt) -- -q
printf '%s\n' -q | grep -m "$((n + 1))" -- -q
printf '%s\n' -q | grep -m $((n + 1)) -- -q  # known false report
printf '%s\n' -q | grep -A $((n + 1)) -e -q  # known false report
printf '%s\n' -q | grep "x " -- -q  # known false report
printf '%s\n' -q | grep $'a\'b' -- -q  # known false report
printf '%s\n' -q | grep "-e a b" -- -q
printf '%s\n' -q | grep '-e' -- -q  # hit
printf '%s\n' -q | grep x "-e" -q
printf '%s\n' -q | grep "-i" -- "a" -q
printf '%s\n' -q | grep '-e a' -- -q
printf '%s\n' -q | grep "-e a \"b" -- -q
printf '%s\n' -q | grep "-e a b" -- '"' -q
printf '%s\n' -q | grep "a b" "-e a b" '-e' -q
printf '%s\n' -q | grep "-e a b" -- "-i" -q  # known false report
printf '%s\n' -q | grep a" b" -- -q  # known false report
printf '%s\n' x | xargs grep -q x
printf '%s\n' x | git grep -q x
"""

# A long argument must not end the match: an expression that is not atomic runs
# into a limit of the regex engine, and every finding in the file is lost. Bare
# words reach it later than quoted ones. Semgrep skips files above 1 MB.
LONG = "b" * 30_000
PLANTED_SH += f"printf '%s\\n' x | grep \"{LONG}\" list.txt\n"
PLANTED_SH += "".join(
    f"printf '%s\\n' x | {command}  # hit\n"
    for word in ("b" * 100_000, f'"{LONG}"')
    for command in (
        f"LC_ALL={word} grep -q x",
        f"grep 2>{word} -q x",
        f"grep -e {word} -q",
        f"grep {word} -q",
        f"grep x>{word} -q",
    )
)
PARSED_SH += "".join(
    f"printf '%s\\n' 'a # b' | grep {option}{word} -q  # hit\n"
    for option in ("-i ", "-e ")
    for word in ("b" * 200_000, f'"{LONG}"', '"' + '\\"' * 15_000 + '"')
)
PARSED_SH += f"printf '%s\\n' 'a # b' | grep \"b {LONG}\" -i -q  # hit\n"
PARSED_SH += "".join(
    f"printf '%s\\n' 'a # b' | grep \"-i b\" {words} x -q  # hit\n"
    for words in (f'{LONG} "c d"', f'x "{LONG}"', f'x "c" {LONG} "d"')
)


def expected_lines(source: str) -> list[int]:
    """Lines a rule reports: marked ones and pipes before a line continuation."""
    return [
        n
        for n, line in enumerate(source.splitlines(), 1)
        if "# hit" in line or "# known false report" in line or line.endswith("| \\")
    ]


def engine_dependent_lines(source: str) -> set[int]:
    """Lines the pinned Semgrep misses and a later one finds: either is fine."""
    return {
        n for n, line in enumerate(source.splitlines(), 1) if "# known miss on " in line
    }


def rule_results(data: dict, rules: tuple[str, ...] = RULE_IDS) -> list[dict]:
    """Findings of the given rules only."""
    return [r for r in data.get("results", []) if r.get("check_id", "").endswith(rules)]


def finding_lines(data: dict, rules: tuple[str, ...] = RULE_IDS) -> list[int]:
    """Lines with a finding; a line more than one rule reports counts once."""
    return sorted({r["start"]["line"] for r in rule_results(data, rules)})


def make_tree(tree: pathlib.Path, source: str) -> pathlib.Path:
    """Write source as the grain score smoke of a small tree that keeps test/."""
    target = tree / SMOKE_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    (tree / ".semgrepignore").write_text("build*/\n", encoding="utf-8")
    target.write_text(source, encoding="utf-8")
    return tree


def step_planted_cases(semgrep_bin: str, tmp: pathlib.Path) -> str | None:
    """(a) Every planted case hits or stays quiet as expected."""
    for name, source, owner in (
        ("PLANTED_SH", PLANTED_SH, REGEX_RULE),
        ("PARSED_SH", PARSED_SH, PARSED_RULE),
    ):
        tree = make_tree(tmp / name, source)
        data = run_semgrep(semgrep_bin, tree, RULE_FILE, 1, tmp / "cfg", hermetic=True)
        ignored = engine_dependent_lines(source)
        expected = expected_lines(source)
        for rules in ((owner,), RULE_IDS):
            lines = [n for n in finding_lines(data, rules) if n not in ignored]
            if lines != expected:
                return (
                    f"step (a): {name}: {' + '.join(rules)}: "
                    f"expected hits on lines {expected}, got {lines}"
                )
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
    lines = finding_lines(data)
    if len(lines) != 1:
        return f"step (b): expected exactly 1 reported line, got {lines}"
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
