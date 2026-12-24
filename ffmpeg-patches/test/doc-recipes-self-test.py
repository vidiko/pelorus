# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Self-test of the zero-copy recipe smoke: plant every defect, require refusal.

Run through doc-recipes-smoke.py --self-test, which passes itself as the
runner module. Doc plants go through --check-doc; execution plants go
through the stub ffmpeg doc-recipes-stub-ffmpeg.py.
"""

import contextlib
import os
import tempfile
from pathlib import Path

R = None  # the runner module, set by self_test()

STUB_FFMPEG = Path(__file__).resolve().with_name("doc-recipes-stub-ffmpeg.py")


def _quiet(fn, *args, **kwargs):
    """Call fn with stdout discarded; return its result."""
    with (
        open(os.devnull, "w", encoding="utf-8") as devnull,
        contextlib.redirect_stdout(devnull),
    ):
        return fn(*args, **kwargs)


def _quiet_deadline(fn, *args, **kwargs):
    """_quiet with a 3 s recipe deadline, so the hang plant ends fast."""
    saved, R.RUN_TIMEOUT_S = R.RUN_TIMEOUT_S, 3
    try:
        return _quiet(fn, *args, **kwargs)
    finally:
        R.RUN_TIMEOUT_S = saved


def _with_pipe_stdin(fn, *args, **kwargs):
    """_quiet with a pipe on fd 0, so a child that inherits stdin is seen."""
    read_fd, write_fd = os.pipe()
    saved = os.dup(0)
    os.dup2(read_fd, 0)
    try:
        return _quiet(fn, *args, **kwargs)
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read_fd, write_fd):
            os.close(fd)


def _self_test_line_ends(clean_doc):
    """U+2028 ends no line in Markdown: it moves no line number, table or section."""
    failures = 0
    header = "| Encoder |"
    marker = "<!-- recipe-run: vulkan-hevc -->"
    plant = clean_doc.replace(header, header + " a\u2028b |", 1)
    plant = plant.replace(marker, "a\u2028## b\n\n" + marker, 1)
    if _quiet(R.check_doc, "test.md", plant) != 0:
        print("self-test FAIL: U+2028 ends a line for check-doc")
        failures += 1
    want = {
        name: (at + 1, fence + 1, command, [n + 1 for n in lines])
        for name, (at, fence, command, lines) in R.collect_marked_recipes(
            clean_doc
        ).items()
    }
    if not want or R.collect_marked_recipes("a\u2028b\n" + clean_doc) != want:
        print("self-test FAIL: U+2028 moves the line numbers of the recipes")
        failures += 1
    return failures


def _self_test_other_blank(clean_doc):
    """A no-break space in a recipe splits no words in sh: check-doc refuses it."""
    failures = 0
    marker = "<!-- recipe-run: vulkan-hevc -->"
    recipe = "```sh\nffmpeg -i a\u00a0#b o.mkv\n```\n"
    for name, plant in (
        ("with a marker", clean_doc.replace(marker, f"{marker}\n\n{recipe}", 1)),
        ("without a marker", clean_doc.replace(marker, f"{recipe}\n{marker}", 1)),
    ):
        rc = _quiet(R.check_doc, "test.md", plant)
        if rc != 2:
            print(f"self-test FAIL: no-break space {name}: rc {rc}, want 2")
            failures += 1
    return failures


def _self_test_fence_rule(clean_doc):
    """check-doc finds the same fences as the recipe gate: each form of fence is
    read to its own closer, and a line the gate cannot place is refused."""
    failures = 0
    marker = "<!-- recipe-run: vulkan-hevc -->"
    recipe = "ffmpeg -i a b"
    tick = "`" * 3
    for name, block, want in (
        ("tilde fence", ("~~~sh", recipe, "~~~"), 1),
        (
            "indented fence",
            ("- a", "", "  " + tick + "sh", "  " + recipe, "  " + tick),
            1,
        ),
        ("four backticks", (tick + "`sh", recipe, tick + "`"), 1),
        ("text after the closer", (tick + "sh", "a", tick + " b", recipe, tick), 2),
        ("fence behind a list marker", ("- " + tick + "sh", recipe, tick), 2),
        ("fence that is never closed", ("~~~sh", recipe), 2),
        ("a heading in a tilde fence", ("~~~text", "## b", "~~~"), 0),
        ("a marker in a fence", (tick + "text", marker, tick), 0),
    ):
        plant = clean_doc.replace(marker, "\n".join((*block, "", marker)), 1)
        rc = _quiet(R.check_doc, "test.md", plant)
        if rc != want:
            print(f"self-test FAIL: {name}: check-doc rc {rc}, want {want}")
            failures += 1
    tilde = clean_doc.replace(marker + "\n\n" + tick, marker + "\n\n~~~", 1)
    head, _, tail = tilde.partition(marker + "\n\n~~~")
    tilde = head + marker + "\n\n~~~" + tail.replace("\n" + tick, "\n~~~", 1)
    if tilde == clean_doc or (
        R.collect_marked_recipes(tilde) != R.collect_marked_recipes(clean_doc)
    ):
        print("self-test FAIL: a marked recipe in a tilde fence is not collected")
        failures += 1
    return failures


def _self_test_unrelated_fence(clean_doc):
    """A fault outside the selected recipe stops check-doc, not a device run; a
    fault in the selected recipe stops both."""
    failures = 0
    marker = "<!-- recipe-run: vulkan-hevc -->"
    tick = "`" * 3
    want = R.collect_marked_recipes(clean_doc)["vulkan-hevc"][2]
    joined = f"{tick}sh\nffmpeg -i a \\ \nb\n{tick}\n"
    other = "<!-- recipe-run: nvenc-nvdec-derived -->"
    head, _, tail = clean_doc.partition(marker)
    for name, text, runs in (
        ("no closing fence", f"{tick}sh\nffmpeg -i a b\n\n{clean_doc}", True),
        ("no closing fence after it", f"{clean_doc}\n{tick}sh\na\n", True),
        ("fence behind a list marker", f"- {tick}sh\n\n{clean_doc}", True),
        ("another recipe", clean_doc.replace(other, f"{other}\n\n{joined}", 1), True),
        ("this recipe", f"{head}{marker}\n\n{joined}{tail}", False),
    ):
        try:
            got = R.collect_marked_recipes(text, ["vulkan-hevc"])
        except R._cdr.GateError:
            got = None
        ok = got is None
        if runs:
            ok = got is not None and [*got] == ["vulkan-hevc"]
            ok = ok and got["vulkan-hevc"][2] == want
        if not ok:
            print(f"self-test FAIL: fault in the document, {name}: got {got}")
            failures += 1
        rc = _quiet(R.check_doc, "test.md", text)
        if rc != 2:
            print(f"self-test FAIL: check-doc with a fault, {name}: rc {rc}, want 2")
            failures += 1
    return failures


def _self_test_repeated_id(clean_doc):
    """A second marker with the id of a selected recipe stops the run: it could
    test the wrong block. Other ids do not matter. A marker inside a code block
    is an example; behind a block without an end it stops the run."""
    failures = 0
    marker = "<!-- recipe-run: vulkan-hevc -->"
    tick = "`" * 3
    example = f"{marker}\n\n~~~sh\nffmpeg -i a b\n~~~\n"
    literal = f"{tick}text\n{example}{tick}\n"
    opened = f"{tick}sh\na\n"
    clean = R.collect_marked_recipes(clean_doc)
    unmarked = clean_doc.replace(marker, "")
    one, other = ["vulkan-hevc"], ["qsv-hevc"]
    for name, text, wanted, ids in (
        ("in an example before", f"{literal}\n{clean_doc}", one, one),
        ("in an example after", f"{clean_doc}\n{literal}", one, one),
        ("in an example, all ids", f"{literal}\n{clean_doc}", None, [*clean]),
        ("only in an example", f"{literal}\n{unmarked}", one, []),
        ("in an example, fault later", f"{literal}\n{clean_doc}\n{opened}", one, one),
        (
            "alone in an example",
            f"{tick}text\n{marker}\n{tick}\n\n{clean_doc}",
            one,
            one,
        ),
        ("in a longer fence", f"{tick}{literal}{tick}{tick}\n\n{clean_doc}", one, one),
        ("behind an open block", f"{opened}{marker}\n\n{unmarked}", one, None),
        (
            "behind an open block, other id",
            f"{opened}{marker}\n\n{unmarked}",
            other,
            other,
        ),
        (
            "behind an open block at the end",
            f"{unmarked}\n{opened}{marker}\n",
            one,
            None,
        ),
        (
            "behind a doubtful end",
            f"- a\n\n  {tick}sh\nb\n{marker}\n  {tick}\n",
            one,
            None,
        ),
        ("before the recipe", f"{example}\n{clean_doc}", one, None),
        ("before the recipe, all ids", f"{example}\n{clean_doc}", None, None),
        ("before the recipe, other id", f"{example}\n{clean_doc}", other, other),
        ("after the recipe", f"{clean_doc}\n{example}", one, None),
        ("without a code block", f"{marker}\n\na\n\n{clean_doc}", one, None),
    ):
        try:
            got = R.collect_marked_recipes(text, wanted)
        except R._cdr.GateError:
            got = None
        ok = got is None if ids is None else got is not None and [*got] == ids
        if not ok or any(got[i][2] != clean[i][2] for i in ids or ()):
            print(f"self-test FAIL: repeated id {name}: got {got}, want {ids}")
            failures += 1
    return failures


def _self_test_doc(clean_doc):
    """Doc plants for --check-doc. Return the failure count."""
    failures = 0
    print("--- self-test: clean doc check ---")
    if R.check_doc(str(R.DOC_PATH), clean_doc) != 0:
        print("self-test FAIL: clean doc failed check-doc")
        failures += 1
    print("--- self-test: doc plants ---")
    derived = "<!-- recipe-run: nvenc-nvdec-derived -->"
    vulkan = "<!-- recipe-run: vulkan-hevc -->"
    fence = "```sh\nffmpeg -i input.mkv out.mkv\n```\n"
    plants_doc = [
        ("fence without marker", clean_doc.replace(derived + "\n\n", "")),
        ("marker without fence", clean_doc + f"\n{derived}\n\nNo fence here.\n"),
        (
            "id without SPEC",
            clean_doc.replace(derived, "<!-- recipe-run: unknown-recipe -->"),
        ),
        (
            "duplicate id",
            clean_doc.replace(derived, f"{derived}\n\n{fence}\n{derived}", 1),
        ),
        (
            "id outside its section",
            clean_doc.replace(vulkan + "\n\n", "<!-- recipe-run: none: moved -->\n\n")
            + f"\n## Notes on Vulkan\n\n{vulkan}\n\n{fence}",
        ),
        (
            "SPEC without marker",
            clean_doc.replace(
                "<!-- recipe-run: vulkan-hevc -->\n\n",
                "<!-- recipe-run: none: skip -->\n\n",
            ),
        ),
    ]
    failures += _self_test_line_ends(clean_doc)
    failures += _self_test_other_blank(clean_doc)
    failures += _self_test_fence_rule(clean_doc)
    failures += _self_test_unrelated_fence(clean_doc)
    failures += _self_test_repeated_id(clean_doc)
    for name, ptext in plants_doc:
        rc = _quiet(R.check_doc, "test.md", ptext)
        if rc != 1:
            print(
                f"self-test FAIL: doc plant '{name}' was not refused by check-doc (rc {rc}, want 1)"
            )
            failures += 1
        else:
            print(f"self-test: doc plant '{name}' correctly refused (rc {rc})")
    return failures


def _self_test_exec_runs(stub_path, stub_dir):
    """Runs through the stub that must pass. Return the failure count."""
    failures = 0
    print("--- self-test: 8-bit recipe without a 10-bit clip ---")
    os.environ["STUB_PLANT"] = "no10bit"
    rc = _quiet(
        R.run_smoke,
        stub_path,
        output_root=Path(stub_dir) / "out-no10bit",
        recipes_filter="nvenc-nvdec-derived",
    )
    if rc != 0:
        print(
            f"self-test FAIL: 8-bit recipe did not run without a 10-bit clip (rc {rc})"
        )
        failures += 1
    else:
        print("self-test: 8-bit recipe ran without a 10-bit clip")
    if os.name != "nt":
        print("--- self-test: recipe run with a pipe on stdin ---")
        os.environ["STUB_PLANT"] = "clean"
        rc = _with_pipe_stdin(
            R.run_smoke,
            stub_path,
            output_root=Path(stub_dir) / "out-stdin",
            recipes_filter="nvenc-nvdec-derived",
        )
        if rc != 0:
            print(f"self-test FAIL: recipe run inherited stdin (rc {rc})")
            failures += 1
        else:
            print("self-test: recipe run got the null device on stdin")
    print("--- self-test: clean stub run ---")
    os.environ["STUB_PLANT"] = "clean"
    rc = _quiet(R.run_smoke, stub_path, output_root=Path(stub_dir) / "out-clean")
    if rc != 0:
        print(f"self-test FAIL: clean stub run failed with rc {rc}")
        failures += 1
    else:
        print("self-test: clean stub run passed")
    return failures


def _self_test_exec_doc(stub_path, stub_dir):
    """run_smoke stops at a fault in a selected recipe and at no other one."""
    failures = 0
    recipe = "nvenc-nvdec-derived"
    clean_path = R.DOC_PATH
    clean_doc = clean_path.read_text(encoding="utf-8")
    tick = "`" * 3
    os.environ["STUB_PLANT"] = "clean"
    for faulty, want in (("vulkan-hevc", 0), (recipe, 1)):
        marker = f"<!-- recipe-run: {faulty} -->"
        fault = f"{marker}\n\n{tick}sh\nffmpeg -i a \\ \nb\n{tick}\n"
        R.DOC_PATH = Path(stub_dir) / f"{faulty}.md"
        R.DOC_PATH.write_text(clean_doc.replace(marker, fault, 1), encoding="utf-8")
        try:
            rc = _quiet(
                R.run_smoke,
                stub_path,
                output_root=Path(stub_dir) / f"out-doc-{faulty}",
                recipes_filter=recipe,
            )
        finally:
            R.DOC_PATH = clean_path
        if rc != want:
            print(f"self-test FAIL: run of {recipe}, fault in {faulty}: rc {rc}")
            failures += 1
    return failures


def _self_test_exec():
    """Execution plants through a stub ffmpeg. Return the failure count."""
    failures = 0
    print("--- self-test: execution plants ---")
    with tempfile.TemporaryDirectory(prefix="pelorus-stub-bin.") as stub_dir:
        stub_path = STUB_FFMPEG
        exec_plants = [
            ("rc!=0", "rc"),
            ("hwdownload in log", "hwdownload"),
            ("auto scale", "autoscale"),
            ("auto scale without formats", "autoscale_unparsed"),
            ("second auto scale without formats", "autoscale_mixed"),
            ("hung recipe run", "hang"),
            ("missing needle", "missing_needle"),
            ("119 frames", "119frames"),
            ("failed encoder probe", "encoders_rc"),
            ("stale output clip", "no_output"),
        ]
        for name, plant_env in exec_plants:
            os.environ["STUB_PLANT"] = plant_env
            out = Path(stub_dir) / f"out-{plant_env}"
            # a clip left by an earlier run must not pass for this run's output
            out.mkdir()
            (out / "nvenc-nvdec-derived.mkv").touch()
            rc = _quiet_deadline(
                R.run_smoke,
                stub_path,
                output_root=out,
                recipes_filter="nvenc-nvdec-derived",
            )
            # a refusal is rc 1; a 77 means every variant skipped and the
            # plant never reached the check it targets
            if rc != 1:
                print(
                    f"self-test FAIL: execution plant '{name}' was not refused (rc {rc}, want 1)"
                )
                failures += 1
            else:
                print(
                    f"self-test: execution plant '{name}' correctly refused (rc {rc})"
                )
        failures += _self_test_exec_runs(stub_path, stub_dir)
        failures += _self_test_exec_doc(stub_path, stub_dir)
    return failures


def _self_test_resolve():
    """FFMPEG_BIN resolution: path, bare name on PATH, missing name."""
    print("--- self-test: FFMPEG_BIN resolution ---")
    failures = 0
    with tempfile.TemporaryDirectory(prefix="pelorus-bin.") as bin_dir:
        exe = Path(bin_dir) / "pelorus-probe-ffmpeg"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o500)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = bin_dir
        try:
            cases = [
                ("absolute path", str(exe), exe),
                ("missing absolute path", str(exe) + "-gone", None),
                ("missing bare name", "pelorus-no-such-ffmpeg", None),
            ]
            if os.name != "nt":  # Windows which() needs a PATHEXT suffix
                cases.append(("bare name on PATH", exe.name, exe))
            for name, value, want in cases:
                got = R.resolve_ffmpeg_bin(value)
                if (got and got.resolve()) != (want and want.resolve()):
                    print(f"self-test FAIL: resolve '{name}' gave {got}, want {want}")
                    failures += 1
                else:
                    print(f"self-test: resolve '{name}' ok")
        finally:
            os.environ["PATH"] = old_path
    return failures


def self_test(runner):
    """Run every plant against the runner module. Return the exit code."""
    global R
    R = runner
    failures = _self_test_doc(R.DOC_PATH.read_text(encoding="utf-8"))
    failures += _self_test_exec()
    failures += _self_test_resolve()
    if failures:
        print(f"doc-recipes-smoke self-test: {failures} failure(s)")
        return 1
    print("doc-recipes-smoke self-test: ok")
    return 0
