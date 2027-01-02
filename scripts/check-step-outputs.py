#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Refuse GitHub Actions step output reads that no prior step writes (PR 513).

Scans `.github/workflows/*.{yml,yaml}` and every tracked `action.{yml,yaml}`
without a third-party YAML dependency.

Findings:
- `steps.ID.outputs.NAME` where `ID` is not defined in the same job or composite
  action, or is read at workflow/job scope before steps run;
- `ID` is defined only on or after the reading step;
- `ID` is a `run:` step whose shell text (and any repository scripts it runs)
  never sends `NAME=` or `NAME<<` to `GITHUB_OUTPUT` (`step_output_writes.py`
  lists the accepted forms);
- `ID` is a local `uses: ./path` action whose `action.yml` does not declare
  `NAME` under `outputs:`;
- a tracked file or a local `uses:` path leads out of the repository.

Limits:
- Remote `uses:` actions (`owner/repo@ref`, `docker://...`) are skipped because
  their `action.yml` metadata lives outside this repository.
- Unsupported YAML constructs (tabs, multi-document streams, anchors/aliases,
  merge keys, flow-style jobs/steps/outputs, an `if:` or `run:` over several
  lines without `|` or `>`, an expression as a mapping key, dynamic
  `id:`/`uses:`/`steps[...]`, and `steps` passed as a whole)
  fail closed with `file:line` rather than being skipped silently.

Usage:
    python3 -I scripts/check-step-outputs.py
    python3 -I scripts/check-step-outputs.py [path/to/workflow.yml ...]
    python3 -I scripts/check-step-outputs.py --self-test
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import pathlib
import re
import sys
import tempfile

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
sys.dont_write_bytecode = True

from cli_args import parse_mixed_args  # noqa: E402
from shell_scan import WORKFLOW_SUFFIXES  # noqa: E402
from python_output_writes import python_writes  # noqa: E402
from step_output_writes import (  # noqa: E402
    MODE_VARIABLE,
    Place,
    plain_blanks,
    raw_blanks,
    scripts_not_read,
    starts_physical,
    step_writes_output,
    with_mode,
)
import step_output_cases  # noqa: E402
import tracked_python  # noqa: E402

ROOT = _SCRIPTS_DIR.parent
# Job keys whose expressions GitHub evaluates after the steps ran.
AFTER_STEPS_KEYS = frozenset({"outputs", "environment"})
DESCRIPTION = "Find workflow or composite-action step outputs that nothing writes."
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
# The escapes of a double-quoted YAML scalar (YAML 1.2.2, section 5.7).
YAML_ESCAPES = dict(
    zip('0abtnvfre "/\\N_LP', '\0\a\b\t\n\v\f\r\x1b "/\\\x85\xa0\u2028\u2029')
)
YAML_ESCAPE_RE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U(000[0-9A-Fa-f]{5}|0010[0-9A-Fa-f]{4})|(.))"
)
YAML_STRING = r"""(?:"(?:[^"\\]|\\.)*(?:"|$)|'(?:[^']|'')*(?:'|$))"""
YAML_STRING_RE = re.compile(YAML_STRING)
YAML_COMMENT_RE = re.compile(r"(?<!\S)#")
# What stands before the value of a line: blanks, list dashes and a key.
YAML_VALUE_RE = re.compile(
    rf"""\s*(?:-\s+)*(?:(?:{YAML_STRING}\s*|[^\s"'#\[{{](?:(?!\s\#|:\s).)*):\s+)?"""
)
# Each string of a flow mapping, or the `#` that starts a comment.
YAML_FLOW_RE = re.compile(
    rf"""(?:[\[{{,]|:(?=\s)|(?<=["']):|^)\s*{YAML_STRING}|(?<!\S)#"""
)
BLOCK_HEADER_RE = re.compile(r"^[|>][+-]?$")
# A `}}` inside a string does not end the expression.
EXPR_BODY_RE = re.compile(r"((?:'[^']*'|(?!\}\})[^'])*)\}\}")
FLOW_START_RE = re.compile(r"\s*(?:[\w\"'-]+:\s+)?\{")
# The key in a flow mapping, `{shell: bash, working-directory: x}`.
SETTING_RES = {
    key: re.compile(
        rf"(?:^|[\s{{,])(?:[\"']{key}[\"']\s*:\s*|{key}\s*:(?:\s+|$))"
        r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*'|[^,}]+)?"
    )
    for key in ("shell", "working-directory")
}
# The value of a key with nothing behind it: it stands on the next line or is null.
UNKNOWN_SETTING = "$"
STEP_OUTPUT_RE = re.compile(
    r"\bsteps"
    r"(?:\.([A-Za-z_][A-Za-z0-9_-]*)"
    r"|\[\s*'([A-Za-z_][A-Za-z0-9_-]*)'\s*\]"
    r"|\[\s*\"([A-Za-z_][A-Za-z0-9_-]*)\"\s*\])"
    r"\.outputs"
    r"(?:\.([A-Za-z_][A-Za-z0-9_-]*)"
    r"|\[\s*'([A-Za-z_][A-Za-z0-9_-]*)'\s*\]"
    r"|\[\s*\"([A-Za-z_][A-Za-z0-9_-]*)\"\s*\])",
    re.IGNORECASE,
)
# A string, with the bracket before it when it is an index such as `['name']`.
STRING_RE = re.compile(r"(\[\s*)?'(?:''|[^'])*'")
# Any other use of the steps context, except a step's outcome or conclusion.
UNREAD_STEPS_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])steps\b(?!\.[A-Za-z_][A-Za-z0-9_-]*\.(?:outcome|conclusion)\b)",
    re.IGNORECASE,
)


def strip_yaml_comment(line: str, *, flow: bool = False) -> str:
    """Remove a trailing `#` comment from a line; FLOW when it starts inside `{` or `[`.

    A quote opens a string only where a value starts: in `a,b's  # x` it is text.
    """
    start = YAML_VALUE_RE.match(line).end()
    if flow or line[start : start + 1] in {"{", "["}:
        hits = YAML_FLOW_RE.finditer(line, 0 if flow else start)
        end = next((hit.start() for hit in hits if hit.group() == "#"), len(line))
        return line[:end]
    string = YAML_STRING_RE.match(line, start)
    comment = YAML_COMMENT_RE.search(line, string.end() if string else start)
    return line[: comment.start()] if comment else line


def yaml_escape(match: re.Match[str]) -> str:
    """Return the character of one YAML escape; an unknown one stays as written."""
    digits = match.group(1) or match.group(2) or match.group(3)
    if digits:
        return chr(int(digits, 16))
    return YAML_ESCAPES.get(match.group(4), match.group(0))


def unquote_scalar(value: str) -> str:
    """Strip matching outer single or double quotes from a YAML scalar."""
    trimmed = value.strip()
    if len(trimmed) >= 2 and trimmed[0] == trimmed[-1] and trimmed[0] in {"'", '"'}:
        inner = trimmed[1:-1]
        if trimmed[0] == "'":
            return inner.replace("''", "'")
        return plain_blanks(YAML_ESCAPE_RE.sub(yaml_escape, raw_blanks(inner)))
    return trimmed


@dataclass(frozen=True)
class OutputRef:
    """One `steps.ID.outputs.NAME` read site with its physical line and order."""

    step_id: str
    output: str
    lineno: int
    reading_step_index: int | None


@dataclass
class StepDef:
    """Parsed step within a job or composite action."""

    index: int
    lineno: int
    step_id: str | None = None
    run_text: str | None = None
    uses: str | None = None
    directory: str | None = None
    shell: str | None = None
    physical: bool = False
    lines: range = range(0)


@dataclass
class ScopeSpec:
    """One job or composite-action execution scope and its output references."""

    label: str
    steps: list[StepDef] = field(default_factory=list)
    refs: list[OutputRef] = field(default_factory=list)
    directory: str | None = None
    shell: str | None = None
    lines: range = range(0)


def shown_path(path: pathlib.PurePath, root: pathlib.PurePath) -> str:
    """Return PATH below ROOT as findings name it: with `/` on every platform."""
    return (path.relative_to(root) if path.is_relative_to(root) else path).as_posix()


def is_scanned_file(path: pathlib.Path, root: pathlib.Path) -> bool:
    """Return True for `.github/workflows/*.{yml,yaml}` and any `action.{yml,yaml}`."""
    rel = path.relative_to(root) if path.is_relative_to(root) else path
    parts = rel.parts
    if len(parts) == 3 and parts[:2] == (".github", "workflows"):
        return path.suffix in WORKFLOW_SUFFIXES
    return is_action_path(path)


def is_action_path(path: pathlib.Path) -> bool:
    """Return True when path names a composite or local action metadata file."""
    return path.name in {"action.yml", "action.yaml"}


def with_newlines(short: str, replaced: str) -> str:
    """Return SHORT with the newlines of REPLACED, so later text keeps its line."""
    return short + "\n" * replaced.count("\n")


def extract_expr_refs(
    expr: str,
    lineno: int,
    display: str,
    reading_step_index: int | None,
    newline_lines: int,
) -> tuple[list[OutputRef], list[str]]:
    """Extract `steps.ID.outputs.NAME` references and reject dynamic indexing.

    A finding names the line it stands on: LINENO and NEWLINE_LINES for each newline
    before it.
    """
    scrubbed = STRING_RE.sub(
        lambda m: m[0] if m[1] else with_newlines("''", m[0]), expr
    )
    refs: list[OutputRef] = []
    for match in STEP_OUTPUT_RE.finditer(scrubbed):
        step_id = match.group(1) or match.group(2) or match.group(3) or ""
        output = match.group(4) or match.group(5) or match.group(6) or ""
        line = lineno + newline_lines * scrubbed.count("\n", 0, match.start())
        refs.append(OutputRef(step_id, output, line, reading_step_index))
    remainder = STEP_OUTPUT_RE.sub(lambda m: with_newlines("", m[0]), scrubbed)
    errors: list[str] = []
    unread = UNREAD_STEPS_RE.search(remainder)
    if unread is not None:
        line = lineno + newline_lines * remainder.count("\n", 0, unread.start())
        errors.append(
            f"{display}:{line}: unsupported dynamic steps output expression in {expr.strip()!r}"
        )
    return refs, errors


def split_expressions(text: str) -> tuple[list[tuple[int, str]], str, int]:
    """Return the `${{ }}` spans, the text with '' in their place and the open offset.

    A span is its offset and its body. The '' keeps the newlines of its span. The open
    offset is that of a `${{` without an end, or -1.

    It stops at the first span without an end, so the time grows with the text only.
    """
    spans: list[tuple[int, str]] = []
    rest: list[str] = []
    at = 0
    for _ in range(text.count("${{")):
        start = text.find("${{", at)
        if start < 0:
            break
        match = EXPR_BODY_RE.match(text, start + 3)
        if match is None:
            return spans, "".join(rest) + text[at:], start
        spans.append((start, match.group(1)))
        rest += [text[at:start], with_newlines("''", match.group())]
        at = match.end()
    return spans, "".join(rest) + text[at:], -1


def line_output_refs(
    text: str,
    lineno: int,
    display: str,
    reading_step_index: int | None,
    *,
    bare_expr: bool = False,
    in_block: bool = False,
) -> tuple[list[OutputRef], list[str]]:
    """Scan `${{ ... }}` spans (or an entire `if:` expression) in text from line LINENO.

    A finding in a block names the line it stands on, and an unclosed span the line
    that opens it. Elsewhere a newline in TEXT is a decoded escape, not a line of the
    file.
    """
    newline_lines = 1 if in_block else 0
    refs: list[OutputRef] = []
    errors: list[str] = []
    if "${{" in text:
        spans, rest, open_at = split_expressions(text)
        if open_at >= 0:
            line = lineno + newline_lines * text.count("\n", 0, open_at)
            return [], [f"{display}:{line}: unclosed '${{{{' expression"]
        for start, body in spans:
            line = lineno + newline_lines * text.count("\n", 0, start)
            found, errs = extract_expr_refs(
                body, line, display, reading_step_index, newline_lines
            )
            refs.extend(found)
            errors.extend(errs)
        if not bare_expr:
            return refs, errors
        text = rest
    if bare_expr:
        found, errs = extract_expr_refs(
            text, lineno, display, reading_step_index, newline_lines
        )
        refs.extend(found)
        errors.extend(errs)
    return refs, errors


def has_yaml_marker(stripped: str) -> bool:
    """True when a line, its value or its list item starts with an anchor, alias or tag."""
    markers = ("&", "*", "!")
    if stripped.startswith(markers):
        return True
    if ":" in stripped:
        return stripped.split(":", 1)[1].lstrip().startswith(markers)
    return stripped.startswith("- ") and stripped[2:].lstrip().startswith(markers)


def check_yaml_line(
    raw: str,
    cleaned: str,
    lineno: int,
    display: str,
    seen_content: bool,
) -> str | None:
    """Refuse YAML constructs this reader does not interpret."""
    indent = len(raw) - len(raw.lstrip(" \t"))
    if "\t" in raw[:indent]:
        return f"{display}:{lineno}: tab indentation is not supported"
    stripped = cleaned.strip()
    if not stripped:
        return None
    if stripped in {"---", "..."}:
        if stripped == "---" and not seen_content and indent == 0:
            return None
        return f"{display}:{lineno}: multiple YAML documents are not supported"
    if stripped.startswith(("%YAML", "%TAG", "?", "<<:")):
        return (
            f"{display}:{lineno}: unsupported YAML directive or key '{stripped[:20]}'"
        )
    kv = split_key_value(stripped)
    if kv is not None and "${{" in kv[0]:
        return f"{display}:{lineno}: an expression as a mapping key is not supported"
    if has_yaml_marker(stripped):
        return f"{display}:{lineno}: YAML anchors, aliases, and tags are not supported"
    return None


def next_nonblank_yaml(
    lines: list[str], idx: int, display: str, seen_content: bool
) -> tuple[int, int, str, str | None]:
    """Skip blank/comment lines; return `(idx, indent, stripped, error)`."""
    for _ in range(len(lines) - idx + 1):
        if idx >= len(lines):
            return idx, -1, "", None
        raw = lines[idx]
        cleaned = strip_yaml_comment(raw)
        stripped = cleaned.strip()
        if not stripped:
            idx += 1
            continue
        err = check_yaml_line(raw, cleaned, idx + 1, display, seen_content)
        if err is not None:
            return idx + 1, -1, "", err
        return idx, len(raw) - len(raw.lstrip(" ")), stripped, None
    return len(lines), -1, "", None


def read_block_scalar(
    lines: list[str],
    start_idx: int,
    parent_indent: int,
    header: str,
    header_lineno: int,
    display: str,
) -> tuple[list[tuple[int, str]], int, str | None]:
    """Read a `|` or `>` YAML block scalar starting on the line after `start_idx`."""
    if not BLOCK_HEADER_RE.fullmatch(header):
        return (
            [],
            start_idx + 1,
            f"{display}:{header_lineno}: unsupported block scalar header {header!r}",
        )
    collected: list[tuple[int, str]] = []
    idx = start_idx + 1
    content_indent: int | None = None
    for _ in range(len(lines) - idx + 1):
        if idx >= len(lines):
            break
        raw = lines[idx]
        if not raw.strip():
            collected.append((idx + 1, ""))
            idx += 1
            continue
        lead = len(raw) - len(raw.lstrip(" \t"))
        if "\t" in raw[:lead]:
            return [], idx + 1, f"{display}:{idx + 1}: tab indentation in block scalar"
        indent = len(raw) - len(raw.lstrip(" "))
        if indent <= parent_indent:
            break
        if content_indent is None or indent < content_indent:
            content_indent = indent
        collected.append((idx + 1, raw))
        idx += 1
    base = content_indent or (parent_indent + 2)
    trimmed = [(ln, text[base:] if len(text) >= base else "") for ln, text in collected]
    return trimmed, idx, None


def split_key_value(stripped: str) -> tuple[str, str] | None:
    """Split `key: value` into `(unquoted_key, stripped_value)`, or None."""
    if ":" not in stripped:
        return None
    key_raw, rest = stripped.split(":", 1)
    if rest and not rest[0].isspace():
        return None
    return unquote_scalar(key_raw.strip()), rest.strip()


def goes_on(lines: list[str], idx: int, key_indent: int) -> bool:
    """True when the value of the key at line IDX goes on in the next line."""
    following = next(
        (line for line in lines[idx + 1 :] if line.strip() and line.lstrip()[0] != "#"),
        "",
    )
    return len(following) - len(following.lstrip(" ")) > key_indent


def join_open_expressions(block: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Join block lines while a `${{` is open, with the newlines that count the lines."""
    joined: list[tuple[int, str]] = []
    is_open = False
    for lineno, text in block:
        if not is_open:
            joined.append((lineno, text))
        else:
            first, before = joined[-1]
            joined[-1] = (first, before + "\n" + text)
            if "}}" not in text:
                continue
        is_open = split_expressions(joined[-1][1])[2] >= 0
    return joined


def consume_value_lines(
    lines: list[str],
    idx: int,
    key_indent: int,
    val: str,
    display: str,
    step_index: int | None,
    *,
    is_if: bool = False,
    is_run: bool = False,
) -> tuple[str, int, list[OutputRef], list[str]]:
    """Read an inline or block-scalar value and collect any step output refs."""
    lineno = idx + 1
    if val[:1] in {"|", ">"}:
        block, next_idx, err = read_block_scalar(
            lines, idx, key_indent, val, lineno, display
        )
        if err is not None:
            return "", next_idx, [], [err]
        refs: list[OutputRef] = []
        errors: list[str] = []
        joiner = " " if val.startswith(">") else "\n"
        for sub_ln, sub_text in join_open_expressions(block):
            found, errs = line_output_refs(
                sub_text,
                sub_ln,
                display,
                step_index,
                bare_expr=is_if,
                in_block=True,
            )
            refs.extend(found)
            errors.extend(errs)
        return joiner.join(t for _, t in block), next_idx, refs, errors
    text = unquote_scalar(val)
    refs, errors = line_output_refs(text, lineno, display, step_index, bare_expr=is_if)
    if (is_if or is_run) and goes_on(lines, idx, key_indent):
        key = "if" if is_if else "run"
        errors.append(f"{display}:{lineno}: multi-line plain '{key}:' is not supported")
    return text, idx + 1, refs, errors


def apply_setting(step: StepDef, key: str, value: str) -> None:
    """Store the `shell` or the `working-directory` of a step."""
    if key == "shell":
        step.shell = value
    else:
        step.directory = value


def apply_step_entry(
    step: StepDef,
    key: str,
    val: str,
    lines: list[str],
    idx: int,
    entry_indent: int,
    is_top_step_key: bool,
    display: str,
) -> tuple[int, list[OutputRef], list[str]]:
    """Apply one key/value inside a step item and advance the line index."""
    lineno = idx + 1
    if is_top_step_key and key in {"with", "env"} and val.startswith(("{", "[")):
        return (
            idx + 1,
            [],
            [f"{display}:{lineno}: flow-style '{key}:' in step is not supported"],
        )
    text, next_idx, refs, errors = consume_value_lines(
        lines,
        idx,
        entry_indent,
        val,
        display,
        step.index,
        is_if=(is_top_step_key and key == "if"),
        is_run=(is_top_step_key and key == "run"),
    )
    if not is_top_step_key:
        return next_idx, refs, errors
    if key == "id":
        if val[:1] in {"|", ">"} or "${{" in val or not IDENT_RE.fullmatch(text):
            errors.append(f"{display}:{lineno}: invalid or dynamic step id {val!r}")
        else:
            step.step_id = text
    elif key == "uses":
        if val[:1] in {"|", ">"} or "${{" in val or not text:
            errors.append(f"{display}:{lineno}: invalid or dynamic uses target {val!r}")
        else:
            step.uses = raw_blanks(text)
    elif key == "run":
        if not val:
            errors.append(
                f"{display}:{lineno}: empty 'run:' value; use inline command or '|' / '>'"
            )
        else:
            step.run_text = raw_blanks(text)
    elif key in SETTING_RES:
        open_end = val[:1] not in {"|", ">"} and goes_on(lines, idx, entry_indent)
        apply_setting(step, key, text if val and not open_end else UNKNOWN_SETTING)
    return next_idx, refs, errors


def parse_step_header(
    step: StepDef,
    lines: list[str],
    start_idx: int,
    dash_indent: int,
    display: str,
) -> tuple[int, int, list[OutputRef], list[str], bool]:
    """Parse the `- ...` opening line of a step; return `(key_indent, next_idx, refs, errs, stop)`."""
    lineno = start_idx + 1
    first_clean = strip_yaml_comment(lines[start_idx])
    after_dash = first_clean[dash_indent + 1 :].strip()
    if after_dash.startswith(("{", "[")):
        err = f"{display}:{lineno}: flow-style step mapping is not supported"
        return dash_indent + 2, start_idx + 1, [], [err], True
    if not after_dash:
        return dash_indent + 2, start_idx + 1, [], [], False
    raw_after = first_clean[dash_indent + 1 :]
    key_indent = dash_indent + 1 + (len(raw_after) - len(raw_after.lstrip(" ")))
    kv = split_key_value(after_dash)
    if kv is None:
        err = f"{display}:{lineno}: malformed step entry {after_dash!r}"
        return key_indent, start_idx + 1, [], [err], True
    next_idx, refs, errs = apply_step_entry(
        step, kv[0], kv[1], lines, start_idx, key_indent, True, display
    )
    return key_indent, next_idx, refs, errs, False


def parse_step_item(
    lines: list[str],
    start_idx: int,
    dash_indent: int,
    step_index: int,
    display: str,
) -> tuple[StepDef, list[OutputRef], int, list[str]]:
    """Parse one `- ...` step mapping starting at `start_idx`."""
    step = StepDef(index=step_index, lineno=start_idx + 1)
    key_indent, idx, refs, errors, stop = parse_step_header(
        step, lines, start_idx, dash_indent, display
    )
    if stop:
        return step, refs, idx, errors
    for _ in range(len(lines) - idx + 1):
        idx, indent, stripped, err = next_nonblank_yaml(lines, idx, display, True)
        if err is not None:
            return step, refs, idx, [*errors, err]
        if indent < 0 or indent < key_indent:
            break
        kv = split_key_value(stripped)
        if kv is None:
            found, errs = line_output_refs(stripped, idx + 1, display, step.index)
            refs.extend(found)
            errors.extend(errs)
            idx += 1
            continue
        idx, new_refs, errs = apply_step_entry(
            step, kv[0], kv[1], lines, idx, indent, indent == key_indent, display
        )
        refs.extend(new_refs)
        errors.extend(errs)
    if (step.run_text is None) == (step.uses is None):
        errors.append(
            f"{display}:{step.lineno}: step must define exactly one of 'run:' or 'uses:'"
        )
    return step, refs, idx, errors


def record_unique_step_id(
    step: StepDef, seen_ids: dict[str, int], display: str, errors: list[str]
) -> None:
    """Record `step.step_id` and append an error on a duplicate id in the same scope."""
    if step.step_id is None:
        return
    key = step.step_id.lower()
    if key in seen_ids:
        errors.append(
            f"{display}:{step.lineno}: duplicate step id '{step.step_id}' "
            f"(first defined at line {seen_ids[key]})"
        )
    else:
        seen_ids[key] = step.lineno


def parse_steps_sequence(
    lines: list[str],
    start_idx: int,
    steps_indent: int,
    steps_lineno: int,
    display: str,
) -> tuple[list[StepDef], list[OutputRef], int, list[str]]:
    """Parse all `- ...` items under a `steps:` block sequence."""
    steps: list[StepDef] = []
    refs: list[OutputRef] = []
    errors: list[str] = []
    seen_ids: dict[str, int] = {}
    dash_indent: int | None = None
    idx = start_idx

    for _ in range(len(lines) - idx + 1):
        idx, indent, stripped, err = next_nonblank_yaml(lines, idx, display, True)
        if err is not None:
            return steps, refs, idx, [*errors, err]
        if (
            indent < 0
            or indent < steps_indent
            or (indent == steps_indent and not stripped.startswith("-"))
        ):
            break
        is_dash = stripped == "-" or stripped.startswith("- ")
        if dash_indent is None:
            if not is_dash:
                err = f"{display}:{idx + 1}: expected '- ' step item under steps:"
                return [], [], idx + 1, [err]
            dash_indent = indent
        if indent != dash_indent or not is_dash:
            err = f"{display}:{idx + 1}: unexpected indentation under steps:"
            return steps, refs, idx + 1, [*errors, err]
        step, step_refs, idx, errs = parse_step_item(
            lines, idx, dash_indent, len(steps), display
        )
        step.lines = range(step.lineno - 1, idx)
        steps.append(step)
        refs.extend(step_refs)
        errors.extend(errs)
        record_unique_step_id(step, seen_ids, display, errors)

    if not steps and not errors:
        errors.append(f"{display}:{steps_lineno}: 'steps:' contains no steps")
    return steps, refs, idx, errors


def parse_outputs_mapping(
    lines: list[str],
    start_idx: int,
    parent_indent: int,
    display: str,
) -> tuple[set[str], list[OutputRef], int, list[str]]:
    """Parse a job or action `outputs:` mapping, returning declared keys and refs."""
    declared: set[str] = set()
    refs: list[OutputRef] = []
    errors: list[str] = []
    child_indent: int | None = None
    idx = start_idx

    for _ in range(len(lines) - idx + 1):
        idx, indent, stripped, err = next_nonblank_yaml(lines, idx, display, True)
        if err is not None:
            return declared, refs, idx, [*errors, err]
        if indent < 0 or indent <= parent_indent:
            break
        if child_indent is None:
            child_indent = indent
        kv = split_key_value(stripped)
        if indent == child_indent:
            if kv is None or not IDENT_RE.fullmatch(kv[0]):
                err = f"{display}:{idx + 1}: invalid output declaration {stripped!r}"
                return declared, refs, idx + 1, [*errors, err]
            declared.add(kv[0])
        val = kv[1] if kv is not None else stripped
        _, idx, new_refs, errs = consume_value_lines(
            lines, idx, indent, val, display, None
        )
        refs.extend(new_refs)
        errors.extend(errs)
    return declared, refs, idx, errors


def hide_flow_values(line: str) -> str:
    """Return a line of a flow mapping with `x` for each character of a quoted value.

    Text in a value, as in `{a: "b, shell: c"}`, is no key. Quoted keys stay.
    """
    for hit in YAML_FLOW_RE.finditer(line):
        string = YAML_STRING_RE.search(hit.group())
        if string and not line[hit.end() :].lstrip().startswith(":"):
            start = hit.start() + string.start() + 1
            size = max(hit.end() - 1 - start, 0)
            line = line[:start] + "x" * size + line[start + size :]
    return line


def setting_on(line: str, name: str, flow: bool) -> str | None:
    """Return the value that LINE gives the key NAME, in or outside a FLOW mapping."""
    if flow:
        match = SETTING_RES[name].search(hide_flow_values(line))
        if match is None:
            return None
        value = line[slice(*match.span(1))].strip() if match.group(1) else ""
    else:
        key, value = split_key_value(line.strip()) or ("", "")
        if key != name:
            return None
    return unquote_scalar(value) if value else UNKNOWN_SETTING


def default_setting(lines: list[str], idx: int, indent: int, name: str) -> str | None:
    """Return the value of the key NAME in the `defaults:` block at line idx, if any.

    A comma or `}` ends an unquoted value only inside a flow mapping.
    """
    flow = False
    for number, raw in enumerate(lines[idx:]):
        line = strip_yaml_comment(raw, flow=flow)
        depth = len(line) - len(line.lstrip(" "))
        if number and line.strip() and depth <= indent:
            break
        flow = flow or FLOW_START_RE.match(line) is not None
        found = setting_on(line, name, flow)
        if found is not None:
            open_end = not flow and goes_on(lines, idx + number, depth)
            return UNKNOWN_SETTING if open_end else found
        flow = flow and not line.rstrip().endswith("}")
    return None


def parse_job_entry(
    scope: ScopeSpec,
    lines: list[str],
    idx: int,
    indent: int,
    prop_indent: int,
    stripped: str,
    display: str,
) -> tuple[int, list[str], bool]:
    """Parse one property inside a job block; return `(next_idx, errors, fatal)`."""
    kv = split_key_value(stripped)
    if indent == prop_indent and kv is not None and kv[0] == "steps":
        if kv[1]:
            return (
                idx + 1,
                [f"{display}:{idx + 1}: flow-style steps are not supported"],
                True,
            )
        steps, step_refs, next_idx, errs = parse_steps_sequence(
            lines, idx + 1, indent, idx + 1, display
        )
        scope.steps.extend(steps)
        scope.refs.extend(step_refs)
        return next_idx, errs, False
    if indent == prop_indent and kv is not None and kv[0] in AFTER_STEPS_KEYS:
        if kv[1] and kv[0] == "environment" and not kv[1].startswith("{"):
            return idx + 1, [], False
        if kv[1]:
            return (
                idx + 1,
                [f"{display}:{idx + 1}: flow-style {kv[0]} are not supported"],
                True,
            )
        _, out_refs, next_idx, errs = parse_outputs_mapping(
            lines, idx + 1, indent, display
        )
        scope.refs.extend(out_refs)
        return next_idx, errs, False
    if indent == prop_indent and kv is not None and kv[0] == "defaults":
        scope.directory = default_setting(lines, idx, indent, "working-directory")
        scope.shell = default_setting(lines, idx, indent, "shell")
    val = kv[1] if kv is not None else stripped
    is_job_if = indent == prop_indent and kv is not None and kv[0] == "if"
    _, next_idx, pre_refs, errs = consume_value_lines(
        lines, idx, indent, val, display, -1, is_if=is_job_if
    )
    scope.refs.extend(pre_refs)
    return next_idx, errs, False


def parse_job_block(
    lines: list[str],
    start_idx: int,
    job_indent: int,
    job_name: str,
    display: str,
) -> tuple[ScopeSpec, int, list[str]]:
    """Parse one job block under `jobs:` into its steps and output references."""
    scope = ScopeSpec(label=f"job '{job_name}'")
    errors: list[str] = []
    prop_indent: int | None = None
    idx = start_idx

    for _ in range(len(lines) - idx + 1):
        idx, indent, stripped, err = next_nonblank_yaml(lines, idx, display, True)
        if err is not None:
            return scope, idx, [*errors, err]
        if indent < 0 or indent <= job_indent:
            break
        if prop_indent is None:
            prop_indent = indent
        idx, errs, fatal = parse_job_entry(
            scope, lines, idx, indent, prop_indent, stripped, display
        )
        errors.extend(errs)
        if fatal:
            return scope, idx, errors
    return scope, idx, errors


def parse_jobs_mapping(
    lines: list[str],
    start_idx: int,
    display: str,
) -> tuple[list[ScopeSpec], int, list[str]]:
    """Parse all jobs under top-level `jobs:`."""
    scopes: list[ScopeSpec] = []
    errors: list[str] = []
    seen_jobs: dict[str, int] = {}
    job_indent: int | None = None
    idx = start_idx

    for _ in range(len(lines) - idx + 1):
        idx, indent, stripped, err = next_nonblank_yaml(lines, idx, display, True)
        if err is not None:
            return scopes, idx, [*errors, err]
        if indent <= 0:
            break
        if job_indent is None:
            job_indent = indent
        kv = split_key_value(stripped)
        if indent != job_indent or kv is None or not IDENT_RE.fullmatch(kv[0]):
            return (
                scopes,
                idx + 1,
                [*errors, f"{display}:{idx + 1}: invalid job key {stripped!r}"],
            )
        if kv[1]:
            return (
                scopes,
                idx + 1,
                [*errors, f"{display}:{idx + 1}: inline job value is not supported"],
            )
        if kv[0] in seen_jobs:
            errors.append(
                f"{display}:{idx + 1}: duplicate job '{kv[0]}' (first defined at line {seen_jobs[kv[0]]})"
            )
        else:
            seen_jobs[kv[0]] = idx + 1
        first = idx
        job_scope, idx, errs = parse_job_block(lines, idx + 1, indent, kv[0], display)
        job_scope.lines = range(first, idx)
        scopes.append(job_scope)
        errors.extend(errs)
    return scopes, idx, errors


def parse_workflow_scopes(text: str, display: str) -> tuple[list[ScopeSpec], list[str]]:
    """Parse a workflow YAML file into per-job ScopeSpec entries."""
    lines = plain_blanks(text).splitlines()
    scopes: list[ScopeSpec] = []
    top_refs: list[OutputRef] = []
    errors: list[str] = []
    saw_jobs = False
    seen_content = False
    directory: str | None = None
    shell: str | None = None
    idx = 0

    for _ in range(len(lines) + 1):
        idx, indent, stripped, err = next_nonblank_yaml(
            lines, idx, display, seen_content
        )
        if err is not None:
            return scopes, [*errors, err]
        if indent < 0:
            break
        if stripped == "---" and not seen_content:
            idx += 1
            continue
        seen_content = True
        kv = split_key_value(stripped)
        if indent == 0 and kv is not None and kv[0] == "jobs":
            if kv[1]:
                return scopes, [
                    *errors,
                    f"{display}:{idx + 1}: inline jobs value is not supported",
                ]
            saw_jobs = True
            job_scopes, idx, errs = parse_jobs_mapping(lines, idx + 1, display)
            scopes.extend(job_scopes)
            errors.extend(errs)
            continue
        if indent == 0 and kv is not None and kv[0] == "defaults":
            directory = default_setting(lines, idx, indent, "working-directory")
            shell = default_setting(lines, idx, indent, "shell")
        val = kv[1] if kv is not None else stripped
        _, idx, refs, errs = consume_value_lines(lines, idx, indent, val, display, -1)
        top_refs.extend(refs)
        errors.extend(errs)

    for scope in scopes:
        if scope.directory is None:
            scope.directory = directory
        if scope.shell is None:
            scope.shell = shell
    if top_refs:
        scopes.append(ScopeSpec(label="workflow top level", refs=top_refs))
    if not saw_jobs and not errors:
        errors.append(f"{display}:1: workflow has no top-level 'jobs:' mapping")
    return scopes, errors


def validate_action_using(
    using: str | None,
    saw_steps: bool,
    runs_lineno: int,
    display: str,
    errors: list[str],
) -> None:
    """Validate `runs.using` and `runs.steps` presence for an action file."""
    if using is None:
        errors.append(f"{display}:{runs_lineno}: action 'runs:' lacks 'using:'")
    elif using == "composite" and not saw_steps and not errors:
        errors.append(
            f"{display}:{runs_lineno}: composite action 'runs:' lacks 'steps:'"
        )
    elif using != "composite" and not (using.startswith("node") or using == "docker"):
        errors.append(f"{display}:{runs_lineno}: unsupported action runtime {using!r}")


def parse_action_runs(
    lines: list[str],
    start_idx: int,
    runs_indent: int,
    runs_lineno: int,
    scope: ScopeSpec,
    display: str,
) -> tuple[int, list[str]]:
    """Parse an action's `runs:` mapping, populating steps for composite actions."""
    errors: list[str] = []
    using: str | None = None
    saw_steps = False
    prop_indent: int | None = None
    idx = start_idx

    for _ in range(len(lines) - idx + 1):
        idx, indent, stripped, err = next_nonblank_yaml(lines, idx, display, True)
        if err is not None:
            return idx, [*errors, err]
        if indent < 0 or indent <= runs_indent:
            break
        if prop_indent is None:
            prop_indent = indent
        kv = split_key_value(stripped)
        if indent == prop_indent and kv is not None and kv[0] == "using":
            using = unquote_scalar(kv[1])
            idx += 1
            continue
        if indent == prop_indent and kv is not None and kv[0] == "steps":
            if kv[1]:
                return idx + 1, [
                    *errors,
                    f"{display}:{idx + 1}: flow-style steps are not supported",
                ]
            saw_steps = True
            steps, refs, idx, errs = parse_steps_sequence(
                lines, idx + 1, indent, idx + 1, display
            )
            scope.steps.extend(steps)
            scope.refs.extend(refs)
            errors.extend(errs)
            continue
        val = kv[1] if kv is not None else stripped
        _, idx, refs, errs = consume_value_lines(lines, idx, indent, val, display, -1)
        scope.refs.extend(refs)
        errors.extend(errs)

    validate_action_using(using, saw_steps, runs_lineno, display, errors)
    return idx, errors


def parse_action_top_entry(
    scope: ScopeSpec,
    declared_outputs: set[str],
    lines: list[str],
    idx: int,
    indent: int,
    stripped: str,
    display: str,
) -> tuple[int, bool, list[str], bool]:
    """Parse one top-level entry in `action.yml`; return `(next_idx, saw_runs, errs, fatal)`."""
    kv = split_key_value(stripped)
    if indent == 0 and kv is not None and kv[0] == "outputs":
        if kv[1]:
            return (
                idx + 1,
                False,
                [f"{display}:{idx + 1}: flow-style outputs are not supported"],
                True,
            )
        outs, out_refs, next_idx, errs = parse_outputs_mapping(
            lines, idx + 1, indent, display
        )
        declared_outputs.update(outs)
        scope.refs.extend(out_refs)
        return next_idx, False, errs, False
    if indent == 0 and kv is not None and kv[0] == "runs":
        if kv[1]:
            return (
                idx + 1,
                True,
                [f"{display}:{idx + 1}: inline runs value is not supported"],
                True,
            )
        next_idx, errs = parse_action_runs(
            lines, idx + 1, indent, idx + 1, scope, display
        )
        return next_idx, True, errs, False
    val = kv[1] if kv is not None else stripped
    _, next_idx, refs, errs = consume_value_lines(lines, idx, indent, val, display, -1)
    scope.refs.extend(refs)
    return next_idx, False, errs, False


def parse_action_file(text: str, display: str) -> tuple[ScopeSpec, set[str], list[str]]:
    """Parse an `action.yml` file into its composite ScopeSpec and declared outputs."""
    lines = plain_blanks(text).splitlines()
    scope = ScopeSpec(label="composite action")
    declared_outputs: set[str] = set()
    errors: list[str] = []
    saw_runs = False
    seen_content = False
    idx = 0

    for _ in range(len(lines) + 1):
        idx, indent, stripped, err = next_nonblank_yaml(
            lines, idx, display, seen_content
        )
        if err is not None:
            return scope, declared_outputs, [*errors, err]
        if indent < 0:
            break
        if stripped == "---" and not seen_content:
            idx += 1
            continue
        seen_content = True
        idx, is_runs, errs, fatal = parse_action_top_entry(
            scope, declared_outputs, lines, idx, indent, stripped, display
        )
        saw_runs = saw_runs or is_runs
        errors.extend(errs)
        if fatal:
            return scope, declared_outputs, errors

    if not saw_runs and not errors:
        errors.append(f"{display}:1: action file has no top-level 'runs:' mapping")
    return scope, declared_outputs, errors


def resolve_local_action_outputs(
    uses_target: str,
    repo_root: pathlib.Path,
    cache: dict[str, tuple[set[str] | None, str | None]],
) -> tuple[set[str] | None, str | None]:
    """Return `(declared_outputs, error)` for a local `./...` action target."""
    if uses_target in cache:
        return cache[uses_target]
    action_dir = repo_root / uses_target
    action_file = next(
        (
            action_dir / candidate
            for candidate in ("action.yml", "action.yaml")
            if (action_dir / candidate).is_file()
        ),
        None,
    )
    if action_file is None:
        result = (
            None,
            f"local action '{uses_target}' has no action.yml in this checkout, "
            "so its outputs are not verified",
        )
        cache[uses_target] = result
        return result
    if not action_file.resolve().is_relative_to(repo_root.resolve()):
        result = (None, f"local action '{uses_target}' is outside the repository")
        cache[uses_target] = result
        return result
    try:
        raw = action_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        result = (None, f"cannot read local action '{uses_target}': {exc}")
        cache[uses_target] = result
        return result
    display = shown_path(action_file, repo_root)
    _, declared, errors = parse_action_file(raw, display)
    result = (
        (None, f"local action '{uses_target}' failed parse: {errors[0]}")
        if errors
        else (declared, None)
    )
    cache[uses_target] = result
    return result


def step_place(step: StepDef, scope: ScopeSpec, repo_root: pathlib.Path) -> Place:
    """Return where a step runs; its own `working-directory` goes before the default.

    No path of this repository has a character that cannot be printed.
    """
    directory = scope.directory if step.directory is None else step.directory
    text = directory or ""
    named = text.isprintable() and "${{" not in text
    fixed = named and not text.startswith(("/", "~", "$"))
    return Place(repo_root, text if fixed else None, step.physical)


def missing_write(
    step: StepDef, output: str, scope: ScopeSpec, repo_root: pathlib.Path
) -> str | None:
    """Return why a `run:` step gives no OUTPUT, None when it writes it."""
    text = step.run_text or ""
    place = step_place(step, scope, repo_root)
    if step_writes_output(text, output, place):
        return None
    scripts = scripts_not_read(text, place)
    if not scripts:
        return f"is a run: step that never writes '{output}' to GITHUB_OUTPUT"
    return (
        f"is a run: step with no write of '{output}' that this check can see: it did "
        f"not read {', '.join(scripts)}, whose working directory it does not know"
    )


def outside_action_findings(
    scope: ScopeSpec, display: str, repo_root: pathlib.Path
) -> list[str]:
    """Report each local `uses:` path that leads out of the repository."""
    root = repo_root.resolve()
    return [
        f"{display}:{step.lineno}: local action '{step.uses}' is outside the repository"
        for step in scope.steps
        if (step.uses or "").startswith("./")
        and not (root / (step.uses or "")).resolve().is_relative_to(root)
    ]


def verify_scope_refs(
    scope: ScopeSpec,
    display: str,
    repo_root: pathlib.Path,
    action_cache: dict[str, tuple[set[str] | None, str | None]],
) -> list[str]:
    """Check every `steps.ID.outputs.NAME` reference in one job or action scope."""
    by_id = {s.step_id.lower(): s for s in scope.steps if s.step_id is not None}
    findings = outside_action_findings(scope, display, repo_root)
    for ref in scope.refs:
        target = by_id.get(ref.step_id.lower())
        if target is None:
            findings.append(
                f"{display}:{ref.lineno}: step '{ref.step_id}' is not defined in {scope.label}"
            )
            continue
        if (
            ref.reading_step_index is not None
            and target.index >= ref.reading_step_index
        ):
            findings.append(
                f"{display}:{ref.lineno}: step '{ref.step_id}' is defined at line "
                f"{target.lineno}, not before this read"
            )
            continue
        if target.run_text is not None:
            reason = missing_write(target, ref.output, scope, repo_root)
            if reason is not None:
                findings.append(
                    f"{display}:{ref.lineno}: step '{ref.step_id}' "
                    f"(line {target.lineno}) {reason}"
                )
            continue
        if target.uses is not None and target.uses.startswith("./"):
            declared, err = resolve_local_action_outputs(
                target.uses, repo_root, action_cache
            )
            if err is not None:
                findings.append(f"{display}:{ref.lineno}: {err}")
            elif declared is not None and ref.output.lower() not in {
                name.lower() for name in declared
            }:
                findings.append(
                    f"{display}:{ref.lineno}: local action '{target.uses}' "
                    f"(step '{target.step_id}', line {target.lineno}) does not declare "
                    f"output '{ref.output}'"
                )
    return findings


def step_shell(step: StepDef, scope: ScopeSpec) -> str:
    """Return the shell that runs a step; one that is not known counts as `bash -P`."""
    shell = (scope.shell if step.shell is None else step.shell) or ""
    return "bash -P" if shell == UNKNOWN_SETTING or "${{" in shell else shell


def exports_mode(step: StepDef, lines: list[str]) -> bool:
    """True when a `run:` step names SHELLOPTS and the file that sets variables."""
    text = "\n".join(lines[step.lines.start : step.lines.stop])
    named = MODE_VARIABLE in (step.run_text or "")
    return named and re.search(r"GITHUB_ENV|github\.env\b", text) is not None


def gets_mode(
    step: StepDef, scope: ScopeSpec, scopes: list[ScopeSpec], lines: list[str]
) -> bool:
    """True when the variable SHELLOPTS can be set for a step.

    Its name counts in the step, in its job outside the other steps, and in the
    workflow outside the jobs. An earlier step of the job can set it for the later ones.
    """
    others = [item.lines for item in scopes if item is not scope]
    others += [item.lines for item in scope.steps if item is not step]
    plain = (YAML_ESCAPE_RE.sub(yaml_escape, line) for line in lines)
    named = (at for at, line in enumerate(plain) if MODE_VARIABLE in line)
    if any(all(at not in span for span in others) for at in named):
        return True
    return any(exports_mode(item, lines) for item in scope.steps[: step.index])


def check_text(
    text: str,
    display: str,
    is_action: bool,
    repo_root: pathlib.Path,
) -> list[str]:
    """Parse and check one workflow or composite-action YAML document."""
    if is_action:
        scope, _, errors = parse_action_file(text, display)
        scopes = [scope]
    else:
        scopes, errors = parse_workflow_scopes(text, display)
    findings = list(errors)
    action_cache: dict[str, tuple[set[str] | None, str | None]] = {}
    lines = plain_blanks(text).splitlines()
    for scope, step in [(item, step) for item in scopes for step in item.steps]:
        if step.run_text is not None:
            step.physical = gets_mode(step, scope, scopes, lines)
            starts = step.physical or starts_physical(step_shell(step, scope))
            step.run_text = with_mode(step.run_text, physical=starts)
    for item in scopes:
        findings.extend(verify_scope_refs(item, display, repo_root, action_cache))
    return findings


def check_files(
    files: list[pathlib.Path], repo_root: pathlib.Path = ROOT, *, tracked: bool = False
) -> list[str]:
    """Scan workflow and composite-action files on disk.

    With TRACKED a file that is a link out of the repository is a finding. A file
    named on the command line may be anywhere.
    """
    findings: list[str] = []
    for path in files:
        resolved = path.resolve()
        root_resolved = repo_root.resolve()
        inside = resolved.is_relative_to(root_resolved)
        display = shown_path(resolved if inside else path, root_resolved)
        if tracked and not inside:
            findings.append(f"{display}:1: links outside the repository")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            findings.append(f"{display}:1: cannot read: {exc}")
            continue
        findings.extend(check_text(text, display, is_action_path(path), repo_root))
    return findings


SELF_TEST_CASES: tuple[tuple[str, dict[str, str], str, str | None], ...] = (
    (
        "planted_id_without_github_output_write",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: image\n        run: image=ghcr.io/x\n"
                "      - run: echo ${{ steps.image.outputs.name }}\n"
            )
        },
        ".github/workflows/w.yml",
        "is a run: step that never writes 'name' to GITHUB_OUTPUT",
    ),
    (
        "planted_wrong_output_name",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                '      - id: image\n        run: echo "other=1" >> "$GITHUB_OUTPUT"\n'
                "      - run: echo ${{ steps.image.outputs.name }}\n"
            )
        },
        ".github/workflows/w.yml",
        "is a run: step that never writes 'name' to GITHUB_OUTPUT",
    ),
    (
        "planted_commented_write_only",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: image\n        run: |\n"
                '          # echo "name=1" >> "$GITHUB_OUTPUT"\n'
                "          echo ok\n"
                "      - run: echo ${{ steps.image.outputs.name }}\n"
            )
        },
        ".github/workflows/w.yml",
        "is a run: step that never writes 'name' to GITHUB_OUTPUT",
    ),
    (
        "planted_undefined_step_id",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  a:\n    runs-on: ubuntu-26.04\n    steps:\n"
                '      - id: shared\n        run: echo "v=1" >> "$GITHUB_OUTPUT"\n'
                "  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - run: echo ${{ steps.shared.outputs.v }}\n"
            )
        },
        ".github/workflows/w.yml",
        "step 'shared' is not defined in job 'b'",
    ),
    (
        "planted_defined_after_reader",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - if: steps.later.outputs.ok == 'true'\n        run: echo hi\n"
                '      - id: later\n        run: echo "ok=true" >> "$GITHUB_OUTPUT"\n'
            )
        },
        ".github/workflows/w.yml",
        "step 'later' is defined at line 9, not before this read",
    ),
    (
        "planted_self_read_on_same_step",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: same\n        env:\n          X: ${{ steps.same.outputs.v }}\n"
                '        run: echo "v=1" >> "$GITHUB_OUTPUT"\n'
            )
        },
        ".github/workflows/w.yml",
        "step 'same' is defined at line 7, not before this read",
    ),
    (
        "planted_local_action_missing_output",
        {
            ".github/actions/demo/action.yml": (
                "name: Demo\noutputs:\n  known:\n    value: ${{ steps.s.outputs.known }}\n"
                "runs:\n  using: composite\n  steps:\n"
                '    - id: s\n      shell: bash\n      run: echo "known=1" >> "$GITHUB_OUTPUT"\n'
            ),
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: act\n        uses: ./.github/actions/demo\n"
                "      - run: echo ${{ steps.act.outputs.missing }}\n"
            ),
        },
        ".github/workflows/w.yml",
        "local action './.github/actions/demo' (step 'act', line 7) does not declare output 'missing'",
    ),
    (
        "clean_local_action_output_in_other_case",
        {
            ".github/actions/demo/action.yml": (
                "name: Demo\noutputs:\n  Known:\n    value: x\n"
                "runs:\n  using: composite\n  steps:\n"
                "    - shell: bash\n      run: echo hi\n"
            ),
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: act\n        uses: ./.github/actions/demo\n"
                "      - run: echo ${{ steps.act.outputs.kNOWN }}\n"
            ),
        },
        ".github/workflows/w.yml",
        None,
    ),
    (
        "clean_local_action_with_a_wide_blank",
        {
            ".github/actions/a\u00a0b/action.yml": (
                "name: Demo\noutputs:\n  known:\n    value: x\n"
                "runs:\n  using: composite\n  steps:\n"
                "    - shell: bash\n      run: echo hi\n"
            ),
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: act\n        uses: ./.github/actions/a\u00a0b\n"
                '      - id: esc\n        uses: "./.github/actions/a\\_b"\n'
                "      - run: echo ${{ steps.act.outputs.known }} ${{ steps.esc.outputs.known }}\n"
            ),
        },
        ".github/workflows/w.yml",
        None,
    ),
    (
        "planted_composite_action_unwritten_output",
        {
            ".github/actions/bad/action.yml": (
                "name: Bad\noutputs:\n  token:\n    value: ${{ steps.gen.outputs.token }}\n"
                "runs:\n  using: composite\n  steps:\n"
                "    - id: gen\n      shell: bash\n      run: echo nope\n"
            )
        },
        ".github/actions/bad/action.yml",
        "is a run: step that never writes 'token' to GITHUB_OUTPUT",
    ),
    (
        "planted_unsupported_flow_step",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - { id: s, run: echo hi }\n"
            )
        },
        ".github/workflows/w.yml",
        ".github/workflows/w.yml:7: flow-style step mapping is not supported",
    ),
    (
        "planted_unsupported_dynamic_steps_index",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - run: echo ${{ steps[matrix.s].outputs.v }}\n"
            )
        },
        ".github/workflows/w.yml",
        ".github/workflows/w.yml:7: unsupported dynamic steps output expression",
    ),
    (
        "planted_shell_variable_is_no_output",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: image\n        run: |\n          name=ghcr.io/x\n"
                '          echo "other=1" >> "$GITHUB_OUTPUT"\n'
                "      - run: echo ${{ steps.image.outputs.name }}\n"
            )
        },
        ".github/workflows/w.yml",
        "is a run: step that never writes 'name' to GITHUB_OUTPUT",
    ),
    (
        "planted_key_after_leading_block_scalar",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - run: |\n          echo hi\n"
                "        env:\n          X: ${{ steps.no.outputs.v }}\n"
            )
        },
        ".github/workflows/w.yml",
        ".github/workflows/w.yml:10: step 'no' is not defined in job 'b'",
    ),
    (
        "planted_continued_plain_if",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - if: github.ref == 'x' &&\n          steps.no.outputs.v == '1'\n"
                "        run: echo hi\n"
            )
        },
        ".github/workflows/w.yml",
        ".github/workflows/w.yml:7: multi-line plain 'if:' is not supported",
    ),
    (
        "planted_whole_steps_context",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - run: echo ${{ toJSON(steps) }}\n"
            )
        },
        ".github/workflows/w.yml",
        ".github/workflows/w.yml:7: unsupported dynamic steps output expression",
    ),
    (
        "clean_step_outcome_and_heredoc_body",
        {
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n    steps:\n"
                "      - id: s\n        run: |\n"
                '          cat >> "$GITHUB_OUTPUT" <<EOF\n          v=1\n          EOF\n'
                "      - if: steps.s.outcome == 'success'\n"
                "        run: echo ${{ steps.s.outputs.v }}\n"
            )
        },
        ".github/workflows/w.yml",
        None,
    ),
    (
        "clean_inline_heredoc_script_local_and_remote_action",
        {
            "scripts/emit_Direct.py": (
                'import os\nwith open(os.environ["GITHUB_OUTPUT"], "a") as f:\n'
                '    f.write("direct=1\\n")\n'
            ),
            "scripts/emit_stdout.py": 'print("piped=true")\n',
            ".github/actions/demo/action.yml": (
                "name: Demo\noutputs:\n  known:\n    value: ${{ steps.s.outputs.known }}\n"
                "runs:\n  using: composite\n  steps:\n"
                '    - id: s\n      shell: bash\n      run: echo "known=1" >> "$GITHUB_OUTPUT"\n'
            ),
            ".github/workflows/w.yml": (
                "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n"
                "    outputs:\n      summary: ${{ steps.multi.outputs.body }}\n"
                "    steps:\n"
                "      - id: multi\n        run: |\n"
                '          echo "plain=ok" >> "$GITHUB_OUTPUT"\n'
                '          cat <<EOF >> "$GITHUB_OUTPUT"\n'
                "          body<<END\n          hello\n          END\n          EOF\n"
                "      - id: by_script\n        run: python3 -I scripts/emit_Direct.py\n"
                '      - id: by_pipe\n        run: python3 -I scripts/emit_stdout.py >> "$GITHUB_OUTPUT"\n'
                "      - id: loc\n        uses: ./.github/actions/demo\n"
                "      - id: rem\n        uses: actions/setup-python@0123456789abcdef0123456789abcdef01234567\n"
                "      - if: steps.by_pipe.outputs.piped == 'true'\n"
                "        run: |\n"
                "          echo ${{ steps.multi.outputs.plain }}\n"
                "          echo ${{ steps.by_script.outputs.direct }}\n"
                "          echo ${{ steps.loc.outputs.known }}\n"
                "          echo ${{ steps.rem.outputs.python-path }}\n"
            ),
        },
        ".github/workflows/w.yml",
        None,
    ),
)


JOB_HEAD = "name: T\non: push\njobs:\n  b:\n    runs-on: ubuntu-26.04\n"
OUT = ' >> "$GITHUB_OUTPUT"\n'
# Shell text of one step, and whether it writes the output `v`.
WRITE_CASES: tuple[tuple[str, str, bool], ...] = (
    ("other_file", 'echo v=1 >> "$GITHUB_ENV"\n', False),
    ("stdout_only", 'echo v=1\necho "w=1"' + OUT, False),
    ("assignment_in_if", "if true; then v=1; fi\necho w=1" + OUT, False),
    ("assignment_after_and", "true && v=1\necho w=1" + OUT, False),
    ("declare", "declare v=1\necho w=1" + OUT, False),
    ("url_query", 'curl "https://x.invalid/?v=1"' + OUT, False),
    ("name_in_text", 'v=1\necho "see GITHUB_OUTPUT"\n', False),
    ("longer_file_variable", 'echo v=1 >> "$GITHUB_OUTPUT_FILE"\n', False),
    ("stderr_only", 'echo v=1 2>> "$GITHUB_OUTPUT"\n', False),
    ("suffix_of_name", "echo dev=1" + OUT, False),
    ("name_inside_value", 'echo "w=a v=1"' + OUT, False),
    ("here_string", "cat <<<v" + OUT + "v=1\nv\n", False),
    ("digit_before_redirect", "echo v=12>>$GITHUB_OUTPUT\n", True),
    ("second_quoted_line", 'echo "w=1\nv=2"' + OUT, True),
    ("name_in_substitution", 'echo "$(echo v=1)"' + OUT, True),
    ("second_loop_value", 'n=w\nn=v\necho "$n=1"' + OUT, True),
    ("block_redirected_elsewhere", "{ echo v=1 > x; echo w=1; }" + OUT, False),
    ("script_only_named", "cat scripts/writes.py\n", False),
    ("script_keyword_argument", "python3 scripts/keyword.py" + OUT, False),
    ("script_comment", "python3 scripts/comment.py" + OUT, False),
    ("script_stdout_dropped", "python3 scripts/prints.py\necho w=1" + OUT, False),
    ("declare_redirected", "declare v=1" + OUT, False),
    ("assignment_before_command", "v=1 echo w=1" + OUT, False),
    ("script_docstring", "python3 scripts/docstring.py" + OUT, False),
    ("python_body_keyword", "python3 - <<'E'" + OUT + "f(a, v=1)\nE\n", False),
    ("python_body_variable", "python3 - <<'E'" + OUT + "v=1\nE\n", False),
    ("echo", "echo v=1" + OUT, True),
    ("printf_literal", "printf 'v=%s\\n' \"$x\"" + OUT, True),
    ("printf_name", 'n=v\nprintf \'%s=%s\\n\' "${n}" "$x"' + OUT, True),
    ("tee", 'echo v=1 | tee -a "$GITHUB_OUTPUT"\n', True),
    ("brace_block", "{\n  echo w=1\n  echo v=1\n}" + OUT, True),
    ("loop_block", "for i in 1 2; do\n  echo v=$i\ndone" + OUT, True),
    ("alias", 'out="$GITHUB_OUTPUT"\necho v=1 >> "$out"\n', True),
    ("heredoc", "cat <<'E'" + OUT + "v=1\nE\n", True),
    ("copied_file", "echo v=1 > t.out\ncat t.out" + OUT, True),
    ("python_body_print", "python3 - <<'E'" + OUT + 'print("v=1")\nE\n', True),
    ("script_writes", "python3 -I scripts/writes.py\n", True),
    ("script_prints_pairs", "python3 scripts/pairs.py" + OUT, True),
    ("script_names_word_only", "python3 scripts/word.py" + OUT, False),
    (
        "script_output_copied",
        'python3 scripts/prints.py > t\ntee -a "$GITHUB_OUTPUT" < t\n',
        True,
    ),
    ("script_prints", "python3 scripts/prints.py" + OUT, True),
    ("shell_script_writes", "bash scripts/writes.sh\n", True),
    ("ansi_c_quote", "printf $'don\\'t # trim'; echo v=1" + OUT, True),
    ("backslash_in_single_quotes", "printf 'a\\'; echo v=1" + OUT, True),
    ("ansi_c_text", "printf $'v=1\\n'" + OUT, True),
    ("last_redirect_elsewhere", 'echo v=1 >> "$GITHUB_OUTPUT" > log\n', False),
    ("last_redirect_is_output", 'echo v=1 > log >> "$GITHUB_OUTPUT"\n', True),
    ("redirect_then_stderr_copy", 'echo v=1 >> "$GITHUB_OUTPUT" >&2\n', False),
    ("redirect_then_stderr_file", 'echo v=1 >> "$GITHUB_OUTPUT" 2> log\n', True),
    ("tee_and_redirect", 'echo v=1 | tee "$GITHUB_OUTPUT" > /dev/null\n', True),
    ("subshell_text_elsewhere", "( echo v=1 > log )" + OUT, False),
    ("subshell_writes", '( echo v=1 >> "$GITHUB_OUTPUT" ) > log\n', True),
    ("stage_sent_elsewhere", "echo v=1 > log | cat" + OUT, False),
    ("stage_piped_on", "echo v=1 | sort | cat" + OUT, True),
    ("write_after_copy", "cat t.out" + OUT + "echo v=1 > t.out\n", False),
    (
        "write_between_copies",
        "cat t.out" + OUT + "echo v=1 > t.out\ncat t.out" + OUT,
        True,
    ),
    ("copy_in_block", "echo v=1 > t.out\n{\n  cat t.out\n}" + OUT, True),
    ("name_from_two_variables", 'a=v\nb=x\necho "$a${b}=1"' + OUT, False),
    ("name_from_unknown_variable", 'echo "v$b=1"' + OUT, False),
    ("name_in_heredoc_variable", "n=v\ncat <<E" + OUT + "$n=1\nE\n", True),
    ("other_letter_case", "echo V=1" + OUT, True),
    (
        "python_only_names_file",
        'python3 - <<E\nprint("GITHUB_OUTPUT")\nprint("v=1")\nE\n',
        False,
    ),
    ("script_logs_only", "python3 scripts/logs.py\n", False),
    ("script_looks_up_only", "python3 scripts/lookup.py\n", False),
    ("script_prints_to_file", "python3 scripts/print_file.py\n", True),
    ("inner_braces_elsewhere", "{\n{ echo v=1; } >> x\necho w=1\n}" + OUT, False),
    (
        "inner_if_elsewhere",
        "{\nif true; then echo v=1; fi >&2\necho w=1\n}" + OUT,
        False,
    ),
    ("inner_loop_elsewhere", "{\nfor i in 1; do echo v=1; done > x\n}" + OUT, False),
    (
        "inner_case_elsewhere",
        "{\ncase a in\na) echo v=1 ;;\nesac > x\n}" + OUT,
        False,
    ),
    ("inner_subshell_elsewhere", "{\n(\necho v=1\n) > x\n}" + OUT, False),
    ("subshell_list_elsewhere", "{ (echo v=1; echo w=1) > x; }" + OUT, False),
    ("deep_block_elsewhere", "{ { { echo v=1; }; } > x; echo w=1; }" + OUT, False),
    ("inner_block_is_output", "{ { echo v=1; }" + OUT + "} > x\n", True),
    (
        "same_lines_inner_output",
        "( (echo v=1; echo w=1)" + OUT.strip() + ") > x\n",
        True,
    ),
    ("after_inner_block", "{ { echo w=1; } > x; echo v=1; }" + OUT, True),
    ("subshell_lines", "(\necho v=1\necho w=1\n)" + OUT, True),
    ("subshell_in_case", "(\ncase a in\na) echo v=1 ;;\nesac\n)" + OUT, True),
    ("block_after_pipe", "echo a | while read -r x; do echo v=1; done" + OUT, True),
    (
        "loop_after_block",
        "{ echo a; } | while read -r x; do\necho v=1\ndone" + OUT,
        True,
    ),
    ("function_block", "function f {\necho a\n}\n{ echo v=1; }" + OUT, True),
    ("keyword_as_argument", "{\necho if\necho v=1\n}" + OUT, True),
    ("block_sent_on_from_file", "{ echo v=1; } > x | cat" + OUT, False),
    ("inner_block_file_then_pipe", "{ { echo v=1; } > x | cat; }" + OUT, False),
    ("inner_tee_passes_on", "{ echo v=1 | tee x; }" + OUT, True),
    ("inner_block_tee_passes_on", "{ { echo v=1; } | tee x; }" + OUT, True),
    ("tee_redirect_after_subshell", "(echo v=1 | tee y > x)" + OUT, False),
    (
        "cat_redirect_is_no_copy",
        "echo v=1 >/dev/null\n(echo w=1 | cat) 2>/dev/null" + OUT,
        False,
    ),
    ("tee_error_file", 'echo v=1 | tee x 2> "$GITHUB_OUTPUT"\n', False),
    ("error_joins_output", "echo v=1" + OUT.rstrip() + " 2>&1\n", True),
    ("quoted_blank_ansi", "echo $'a v=1'" + OUT, False),
    ("block_after_copy", "cat f" + OUT + "{ echo v=1; } > f\n", False),
    (
        "block_starts_where_one_ends",
        "{ echo a\n} > x | { echo v=1\n}" + OUT,
        True,
    ),
    ("closer_as_argument", "{ echo if }; echo v=1; }" + OUT, True),
    (
        "block_after_case_pattern",
        "case a in a) if true; then echo v=1; fi" + OUT.rstrip() + ";; esac\n",
        True,
    ),
    ("function_body", "function f {\necho v=1\n}" + OUT + "f\n", True),
    ("script_other_variable", "python3 scripts/other.py\n", False),
    ("script_text_to_stream", "python3 scripts/stream.py\n", False),
    ("tee_redirected_first", 'echo v=1 | tee > x -a "$GITHUB_OUTPUT"\n', True),
    ("block_into_tee", '{ echo v=1; } | tee -a "$GITHUB_OUTPUT"\n', True),
    ("single_quoted_file", "echo v=1 >> '$GITHUB_OUTPUT'\n", False),
    ("pipe_with_stderr", 'echo v=1 |& tee -a "$GITHUB_OUTPUT"\n', True),
    ("command_prints_nothing", ": v=1" + OUT, False),
    ("test_prints_nothing", "[[ v == v=1 ]]" + OUT, False),
    ("read_prints_nothing", "read -r x <<E" + OUT + "v=1\nE\n", False),
    ("script_prints_to_stderr", "python3 scripts/stderr.py\n", False),
    ("script_reads_a_file", "python3 scripts/reads.py\n", False),
    ("script_stderr_redirected", "python3 scripts/stderr.py" + OUT, False),
    ("script_mode_keyword", "python3 scripts/mode.py\n", True),
    ("name_repeats_one_value", 'n=x\nn=v\nm=\necho "${m}${n}=1"' + OUT, False),
    ("script_write_in_print", "python3 scripts/nested.py\n", True),
    ("script_log_in_print", "python3 scripts/nested_log.py\n", False),
    ("script_log_in_write", "python3 scripts/log_in_write.py\n", False),
    ("body_of_other_stage", "cat <<E >&2 | cat" + OUT + "v=1\nE\n", False),
    ("body_of_first_stage", "cat <<E | cat" + OUT + "v=1\nE\n", True),
    (
        "python_body_of_other_stage",
        "python3 - <<E >&2 | cat" + OUT + 'print("v=1")\nE\n',
        False,
    ),
    ("body_not_read", "echo w=1 <<E" + OUT + "v=1\nE\n", False),
    ("pipe_not_read", "echo v=1 | true" + OUT, False),
    ("pipe_into_echo", "echo v=1 | echo w=1" + OUT, False),
    ("pipe_into_file_reader", "echo v=1 | cat < x" + OUT, False),
    ("pipe_into_body_reader", "echo v=1 | cat <<E" + OUT + "w=1\nE\n", False),
    ("pipe_into_block", "echo v=1 | { cat; echo w=1; }" + OUT, True),
    ("pipe_into_subshell", "echo v=1 | ( cat )" + OUT, True),
    ("pipe_into_later_command", "echo v=1 | { echo w=1; cat; }" + OUT, False),
    ("pipe_into_unknown", "echo v=1 | wc -c" + OUT, False),
    ("pipe_into_cat_file", "echo v=1 | cat x" + OUT, False),
    ("pipe_into_here_string", "echo v=1 | cat <<< w=1" + OUT, False),
    ("pipe_into_head", "echo v=1 | head -n 1" + OUT, True),
    ("pipe_into_sed", "echo v=1 | sed 's/a/b/'" + OUT, True),
    ("pipe_into_sed_file", "echo v=1 | sed 's/a/b/' x" + OUT, False),
    ("read_in_subshell", "( echo v=1 | read -r x )" + OUT, False),
    ("inner_block_into_read", "{\n{ echo v=1; } | read -r x\n}" + OUT, False),
    ("inner_block_into_file_reader", "{\n( echo v=1 ) | cat x\n}" + OUT, False),
    ("inner_block_into_cat", "{\n{ echo v=1; } | cat\n}" + OUT, True),
    ("cat_in_subshell", "( echo v=1 | cat )" + OUT, True),
    (
        "tee_before_read",
        'echo v=1 | tee -a "$GITHUB_OUTPUT" | read -r x\n',
        True,
    ),
    ("loop_word", "(\nfor i in v=1; do :; done\n)" + OUT, False),
    ("loop_word_one_line", "( for i in v=1; do echo w=1; done )" + OUT, False),
    ("loop_word_and_echo", "(\nfor i in 1; do echo v=1; done\n)" + OUT, True),
    ("case_word", "(\ncase v=1 in *) :;; esac\n)" + OUT, False),
    ("case_pattern", '(\ncase w in "v=1") :;; esac\n)' + OUT, False),
    ("case_printed", "(\ncase w in *) echo v=1;; esac\n)" + OUT, True),
    ("select_word", "(\nselect i in v=1; do :; done\n)" + OUT, False),
    ("unknown_command", "make v=1" + OUT, False),
    ("export_function", "export v=1; echo w=1" + OUT, False),
    ("echo_option", "echo -e v=1" + OUT, True),
    ("echo_later_word", "echo w=1 v=1" + OUT, False),
    ("printf_later_field", "printf 'w=%s\\n' v=1" + OUT, False),
    ("printf_line_field", "printf '%s\\n' v=1" + OUT, True),
    ("printf_second_line", "printf 'w=1\\nv=%s\\n' 2" + OUT, True),
    ("echo_other_file_name", 'echo w=1 2> "v=1"' + OUT, False),
    ("body_then_file", "cat <<E < x" + OUT + "v=1\nE\n", False),
    ("body_for_script", "python3 x.py <<E" + OUT + 'print("v=1")\nE\n', False),
    ("copy_not_printed", "echo v=1 > t\nread -r x < t" + OUT, False),
    ("block_pipe_not_read", "{ echo v=1; } | true" + OUT, False),
    (
        "two_bodies_other_stage",
        "cat <<E >&2 | cat <<F" + OUT + "v=1\nE\nw=1\nF\n",
        False,
    ),
    ("two_bodies_own", "cat <<E >&2 | cat <<F" + OUT + "w=1\nE\nv=1\nF\n", True),
    ("two_bodies_last", "cat <<E <<F" + OUT + "v=1\nE\nw=1\nF\n", False),
    ("shell_body_runs", "bash <<'E'" + OUT + "echo v=1\nE\n", True),
    (
        "printer_file_after_cd",
        "python3 scripts/prints.py > t.out\ncd x\ncat t.out" + OUT,
        False,
    ),
    (
        "printer_file_from_cd",
        "python3 scripts/prints.py > t.out\ncd x\ncat ../t.out" + OUT,
        True,
    ),
    ("script_after_cd", "cd scripts\npython3 scripts/writes.py\n", False),
    ("script_after_pushd", "pushd scripts\npython3 scripts/writes.py\n", False),
    ("script_before_cd", "python3 scripts/writes.py\ncd scripts\n", True),
    ("printer_before_cd", "python3 scripts/prints.py" + OUT + "cd x\n", True),
    ("script_absolute", "python3 /scripts/writes.py\n", False),
    ("stderr_pipe_other_file", "echo v=1 > x |& cat" + OUT, False),
    ("python_pair_letter_case", "python3 scripts/upper_pairs.py" + OUT, True),
)
# Output names spelled from repeated variables, and whether the script writes them.
KEY_SCRIPT = 'n=v\nn=w\nm=a\nm=b\necho "${n}${n}-$m-${n}${m}=1"' + OUT
PAIR_SCRIPT = 'a=x\nb=y\necho "${a}$b=1"' + OUT
KEY_CASES = {
    "vv-a-va": True,
    "WW-b-wb": True,
    "vw-a-va": False,
    "vv-a-wa": False,
    "vv-a-vb": False,
    "vv-a-v": False,
    "vv-a-vaa": False,
}
# Where a step starts, the script it runs, and whether that is scripts/writes.py.
DIRECTORY_CASES: tuple[tuple[str, str, str, str, str, bool], ...] = (
    ("step", "", "", "scripts", "writes.py", True),
    ("step_misses", "", "", "scripts", "scripts/writes.py", False),
    ("step_dot", "", "", ".", "./scripts/writes.py", True),
    ("step_quoted", "", "", '"scripts"', "writes.py", True),
    ("step_parent", "", "", "scripts", "../scripts/writes.py", True),
    ("step_leaves", "", "", "..", "scripts/writes.py", False),
    ("step_expression", "", "", "${{ matrix.d }}", "scripts/writes.py", False),
    ("step_expression_up", "", "", "${{ matrix.d }}/..", "scripts/writes.py", False),
    ("step_absolute", "", "", "/scripts", "writes.py", False),
    ("job", "", "scripts", "", "writes.py", True),
    ("job_misses", "", "scripts", "", "scripts/writes.py", False),
    ("workflow", "scripts", "", "", "writes.py", True),
    ("workflow_misses", "scripts", "", "", "scripts/writes.py", False),
    ("job_before_workflow", "x", "scripts", "", "writes.py", True),
    ("step_before_job", "", "x", "scripts", "writes.py", True),
    ("none", "", "", "", "scripts/writes.py", True),
    ("workflow_comma", '"a,b"', "", "", "writes.py", True),
    ("job_comma", "", "'a,b'", "", "writes.py", True),
    ("job_comma_misses", "", '"a,b"', "", "scripts/writes.py", False),
    ("workflow_plain_comma", "a,b", "", "", "writes.py", True),
    ("workflow_plain_brace", "a}b", "", "", "writes.py", True),
    ("job_plain_comma", "", "a,b", "", "writes.py", False),
    ("step_escape_x", "", "", r'"\x73cripts"', "writes.py", True),
    ("step_escape_u", "", "", r'"\u0073cripts"', "writes.py", True),
    ("step_escape_long", "", "", r'"\U00000073cripts"', "writes.py", True),
    ("step_escape_single", "", "", r"'\x73cripts'", "writes.py", False),
    ("step_escape_none", "", "", r'"scripts\0"', "writes.py", False),
    ("step_escape_half", "", "", r'"\ud800"', "writes.py", False),
    ("job_escape", "", r'"\x73cripts"', "", "writes.py", True),
    ("step_next_line", "", "", "\n          other", "scripts/writes.py", False),
    ("workflow_next_line", "\n      other", "", "", "scripts/writes.py", False),
    ("workflow_quote", "a,b's  # note", "", "", "writes.py", True),
    ("workflow_comment", "scripts  # it's here", "", "", "writes.py", True),
    ("workflow_string_hash", '"a #b"  # note', "", "", "writes.py", True),
    ("workflow_goes_on", "scripts\n      other", "", "", "writes.py", False),
    ("step_quote", "", "", "a,b's  # note", "writes.py", True),
    ("step_quote_misses", "", "", "scripts's  # note", "writes.py", False),
    ("step_goes_on", "", "", "scripts\n          other", "writes.py", False),
    ("step_comment_below", "", "", "scripts\n          # note", "writes.py", True),
    ("step_block", "", "", ">-\n          scripts", "writes.py", True),
    ("job_string_hash", "", "'a #b'", "", "writes.py", True),
    ("job_next_line", "", "\n        other", "", "scripts/writes.py", False),
)
# Writes the key only while `cd ..` leaves the link `alias` and not its target.
MOVES = 'echo v=1 > t.out\ncd alias\ncd ..\ncat t.out >> "$GITHUB_OUTPUT"\n'
WRITE_CASE_SCRIPTS = {
    "scripts/writes.py": (
        'import os\nopen(os.environ["GITHUB_OUTPUT"], "a").write("v=1\\n")\n'
    ),
    "a}b/writes.py": (
        'import os\nopen(os.environ["GITHUB_OUTPUT"], "a").write("v=1\\n")\n'
    ),
    "a,b's/writes.py": (
        'import os\nopen(os.environ["GITHUB_OUTPUT"], "a").write("v=1\\n")\n'
    ),
    "a #b/writes.py": (
        'import os\nopen(os.environ["GITHUB_OUTPUT"], "a").write("v=1\\n")\n'
    ),
    "a,b/writes.py": (
        'import os\nopen(os.environ["GITHUB_OUTPUT"], "a").write("v=1\\n")\n'
    ),
    "scripts/prints.py": 'print("v=1")\n',
    "scripts/prints.sh": 'echo "v=1"\n',
    "scripts/drops.sh": 'echo "v=1" > x\necho w=1\n',
    "scripts/moves.sh": MOVES,
    "scripts/moves_physical.sh": f"#!/bin/bash -P\n{MOVES}",
    "scripts/pairs.py": 'for k, x in {"v": 1}.items():\n    print(f"{k}={x}")\n',
    "scripts/word.py": 'print("v")\n',
    "scripts/docstring.py": '"""Text.\n\nv=1\n"""\nprint(2)\n',
    "scripts/keyword.py": "f(v=1)\n",
    "scripts/comment.py": "# v=1\nprint(2)\n",
    "scripts/logs.py": (
        'import os\nopen(os.environ["GITHUB_OUTPUT"], "a").write("w=1\\n")\nprint("v=1")\n'
    ),
    "scripts/lookup.py": 'import os\nx = "v=1", os.getenv("GITHUB_OUTPUT")\n',
    "scripts/print_file.py": (
        'import os\nwith open(os.environ["GITHUB_OUTPUT"], "a") as f:\n    print("v=1", file=f)\n'
    ),
    "scripts/stderr.py": (
        "import logging, os, sys\n"
        'open(os.environ["GITHUB_OUTPUT"], "a").write("w=1\\n")\n'
        'print("v=1", file=sys.stderr)\nsys.stderr.write("v=1")\nlogging.info("v=1")\n'
    ),
    "scripts/reads.py": (
        'import os\nx = open(os.environ["GITHUB_OUTPUT"]).read(), "v=1"\n'
    ),
    "scripts/mode.py": (
        'import os\nwith open(os.environ["GITHUB_OUTPUT"], mode="a") as f:\n'
        '    print("v=1", file=f)\n'
    ),
    "scripts/other.py": (
        'import os\nopen(os.environ["OTHER"], "a").write("v=1 GITHUB_OUTPUT")\n'
    ),
    "scripts/stream.py": (
        "import os, sys\n"
        'text = "v=1", os.environ["GITHUB_OUTPUT"]\nsys.stderr.write(text[0])\n'
    ),
    "scripts/nested.py": (
        'import os\nprint(open(os.environ["GITHUB_OUTPUT"], "a").write("v=1\\n"))\n'
    ),
    "scripts/nested_log.py": (
        "import os\n"
        'print(open(os.environ["GITHUB_OUTPUT"], "a").write("w=1\\n"), "v=1")\n'
    ),
    "scripts/log_in_write.py": (
        "import os\n"
        'open(os.environ["GITHUB_OUTPUT"], "a").write(print("v=1") or "w=1")\n'
    ),
    "scripts/upper_pairs.py": 'for k in ["V"]:\n    print(f"{k}={1}")\n',
    "scripts/writes.sh": 'echo v=1 >> "$GITHUB_OUTPUT"\n',
}
OPENED = 'import os, sys\nout = os.environ["GITHUB_OUTPUT"]\n'
WITH_OUT = OPENED + 'with open(out, "a") as f:\n    '
# Python source, whether its standard output goes to the file, and whether it writes `v`.
PYTHON_CASES: tuple[tuple[str, str, bool, bool], ...] = (
    ("logs_value", WITH_OUT + 'f.write("w=1")\n    print("v=1")\n', False, False),
    ("unused_text", WITH_OUT + 'x = "v=1\\n"\n    f.write("w=1\\n")\n', False, False),
    ("unused_name", WITH_OUT + 'k = "v"\n    f.write(f"{x}={1}")\n', False, False),
    (
        "other_file",
        OPENED + 'open(out, "a").write("w=1")\nopen("x", "a").write("v=1")\n',
        False,
        False,
    ),
    (
        "same_name_other_file",
        WITH_OUT + 'f.write("w=1")\nwith open("x", "w") as f:\n    f.write("v=1")\n',
        False,
        False,
    ),
    (
        "same_name_output_file",
        OPENED + 'with open("x", "w") as f:\n    f.write("w=1")\n'
        'with open(out, "w") as f:\n    f.write("v=1")\n',
        False,
        True,
    ),
    (
        "handle_named_stdout",
        OPENED + 'with open(out, "a") as stdout:\n    stdout.write("v=1\\n")\n',
        False,
        True,
    ),
    (
        "handle_named_stderr",
        OPENED + 'with open(out, "a") as stderr:\n    print("v=1", file=stderr)\n',
        False,
        True,
    ),
    ("real_stdout", OPENED + 'sys.stdout.write("v=1")\n', False, False),
    ("real_stdout_redirected", 'import sys\nsys.stdout.write("v=1")\n', True, True),
    ("imported_stdout", 'from sys import stdout\nstdout.write("v=1")\n', True, True),
    ("read_mode", OPENED + 'open(out, "r").write("v=1")\n', False, False),
    ("no_mode", OPENED + 'open(out).write("v=1")\n', False, False),
    ("variable", WITH_OUT + 'x = "v=1\\n"\n    f.write(x)\n', False, True),
    ("sum", WITH_OUT + 'f.write("v=" + x + "\\n")\n', False, True),
    ("later_in_sum", WITH_OUT + 'f.write("w=" + "v=1")\n', False, False),
    ("later_in_text", WITH_OUT + 'f.write(f"w={x} v=1")\n', False, False),
    ("second_line", WITH_OUT + 'f.write(f"w={x}\\nv={x}\\n")\n', False, True),
    ("line_variable", WITH_OUT + 'x = "v=1"\n    f.write(f"{x}\\n")\n', False, True),
    (
        "value_variable",
        WITH_OUT + 'x = "v=1"\n    f.write(f"w={x}\\n")\n',
        False,
        False,
    ),
    ("print_words", 'print("w=1", "v=1")\n', True, False),
    ("print_lines", 'print("w=1", "v=1", sep="\\n")\n', True, True),
    ("print_list", 'x = ["w=1", "v=1"]\nprint(*x, sep="\\n")\n', True, True),
    ("print_list_words", 'x = ["w=1", "v=1"]\nprint(*x)\n', True, False),
    ("lines", OPENED + 'open(out, "a").writelines(["w=1", "v=1"])\n', False, True),
    (
        "joined",
        WITH_OUT + 'x = []\n    x.append("v=1")\n    f.write("\\n".join(x))\n',
        False,
        True,
    ),
    ("joined_words", WITH_OUT + 'f.write(" ".join(["w", "v=1"]))\n', False, False),
    (
        "dictionary_keys",
        WITH_OUT + 'for k, x in {"v": 1}.items():\n        f.write(f"{k}={x}\\n")\n',
        False,
        True,
    ),
    (
        "dictionary_values",
        WITH_OUT + 'for k, x in {"w": "v"}.items():\n        f.write(f"{k}={x}\\n")\n',
        False,
        False,
    ),
    (
        "dictionary_entry",
        WITH_OUT
        + 'd = {}\n    d["v"] = 1\n    for k in d:\n        f.write(f"{k}=1")\n',
        False,
        True,
    ),
    (
        "other_loop",
        'for k in ["v"]:\n    pass\nfor k in ["w"]:\n    print(f"{k}=1")\n',
        True,
        False,
    ),
    (
        "comprehension",
        'k = "w"\nprint("\\n".join(f"{k}=1" for k in ["v"]))\n',
        True,
        True,
    ),
    (
        "pair_function",
        OPENED + 'def put(f, k, x):\n    f.write(f"{k}={x}\\n")\n'
        'with open(out, "a") as f:\n    put(f, "v", 1)\n',
        False,
        True,
    ),
    (
        "pair_function_value",
        OPENED + 'def put(f, k, x):\n    f.write(f"{k}={x}\\n")\n'
        'with open(out, "a") as f:\n    put(f, "w", "v")\n',
        False,
        False,
    ),
    (
        "default_parameter",
        'def put(k="v", *, x="w"):\n    print(f"{k}={x}")\nput()\n',
        True,
        True,
    ),
    ("returned", 'def a():\n    return "v=1"\nprint(a())\n', True, True),
    ("yielded", 'def a():\n    yield "v=1"\nprint(*a(), sep="\\n")\n', True, True),
    ("not_returned", 'def a():\n    x = "v=1"\nprint(a())\n', True, False),
    (
        "path_object",
        'import os\nfrom pathlib import Path\np = Path(os.getenv("GITHUB_OUTPUT", ""))\n'
        'with p.open("a") as f:\n    f.write("v=1\\n")\n',
        False,
        True,
    ),
    (
        "path_write",
        'import os, pathlib\npathlib.Path(os.environ["GITHUB_OUTPUT"]).write_text("v=1")\n',
        False,
        True,
    ),
    (
        "file_beside",
        OPENED + 'open(out + ".log", "a").write("v=1")\n',
        False,
        False,
    ),
    (
        "other_mapping",
        'x = {}\nopen(x["GITHUB_OUTPUT"], "a").write("v=1")\n',
        False,
        False,
    ),
    (
        "environment_alias",
        'import os\ne = os.environ\nopen(e.get("GITHUB_OUTPUT"), "a").write("v=1")\n',
        False,
        True,
    ),
    ("condition", 'print("v=1" if x else "w=1")\n', True, True),
    ("condition_test", 'print("w=1" if x == "v=1" else "w=2")\n', True, False),
    ("index", 'print({"v=1": "w=1"}["v=1"])\n', True, False),
    ("list_index", 'x = ["w=1", "v=1"]\nprint(x[0])\n', True, False),
    ("unpacked", 'a, b = "v=1", "w=1"\nprint(a)\n', True, True),
    ("unpacked_other", 'a, b = "v=1", "w=1"\nprint(b)\n', True, False),
    ("quoted_key", 'k = "v"\nprint(f"{k!r}=1")\n', True, False),
    ("bytes", OPENED + 'open(out, "ab").write(b"v=1")\n', False, True),
    (
        "global_name",
        'x = ""\ndef a():\n    global x\n    x = "v=1"\na()\nprint(x)\n',
        True,
        True,
    ),
    ("local_name", 'x = "w=1"\ndef a():\n    x = "v=1"\nprint(x)\n', True, False),
    ("walrus", 'print((x := "v=1"))\n', True, True),
    ("zip", 'for k, x in zip(["v"], [1]):\n    print(f"{k}={x}")\n', True, True),
    ("cycle", 'a = b\nb = a\nprint(f"{a}=1")\n', True, False),
    ("syntax_error", 'print("v=1"\n', True, False),
)
READS_V = "is a run: step that never writes 'v' to GITHUB_OUTPUT"
NOT_READ = "whose working directory it does not know"
# The cases whose script the check cannot read, so that it says so.
NOT_READ_CASES = frozenset(
    {"script_after_cd", "script_after_pushd", "step_expression"}
    | {"step_expression_up", "step_absolute"}
    | {"step_escape_none", "step_escape_half"}
    | {"step_next_line", "workflow_next_line", "job_next_line"}
    | {"workflow_goes_on", "step_goes_on"}
)
NO_STEP = "step 'no' is not defined in job 'b'"
# YAML below `runs-on:`, and the finding it must give (None: no finding).
MOVED = (
    "        run: |\n          mkdir -p r/s\n          ln -s r/s alias\n          echo v=1 > t.out\n"
    "          cd alias\n          cd ..\n          cat t.out >> $GITHUB_OUTPUT\n"
    "      - run: a ${{ steps.s.outputs.v }}\n"
)
YAML_CASES: tuple[tuple[str, str, str | None], ...] = (
    ("shell_plain", f"    steps:\n      - id: s\n        shell: bash\n{MOVED}", None),
    (
        "shell_physical",
        f"    steps:\n      - id: s\n        shell: bash -P {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_script_argument",
        f"    steps:\n      - run: bash x.sh -DP=1 && sh y.sh -Prelease\n      - id: s\n        shell: bash\n{MOVED}",
        None,
    ),
    (
        "shell_physical_not_last",
        f"    steps:\n      - id: s\n        shell: bash -oe physical {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_quoted",
        f"    steps:\n      - id: s\n        shell: 'bash -e -o physical {{0}}'\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_default",
        f"    defaults:\n      run:\n        shell: /bin/bash -eP {{0}}\n    steps:\n      - id: s\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_variable",
        f"    env:\n      SHELLOPTS: physical\n    steps:\n      - id: s\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_of_other_step",
        f'    steps:\n      - shell: bash -P {{0}}\n        run: "a\\nb"\n        env:\n          SHELLOPTS: physical\n      - id: s\n{MOVED}',
        None,
    ),
    (
        "shell_physical_of_other_job",
        f"    steps:\n      - id: s\n{MOVED}  c:\n    runs-on: x\n    env:\n      SHELLOPTS: physical\n"
        "    defaults:\n      run:\n        shell: bash -P {0}\n    steps:\n      - run: ls\n",
        None,
    ),
    (
        "shell_physical_default_not_used",
        f"    defaults:\n      run:\n        shell: bash -P {{0}}\n    steps:\n      - id: s\n        shell: bash\n{MOVED}",
        None,
    ),
    (
        "shell_physical_default_of_workflow",
        f"    steps:\n      - id: s\n{MOVED}defaults:\n  run:\n    shell: bash -P {{0}}\n",
        READS_V,
    ),
    (
        "shell_job_default_before_workflow",
        f"    defaults:\n      run:\n        shell: bash\n    steps:\n      - id: s\n{MOVED}defaults:\n  run:\n    shell: bash -P {{0}}\n",
        None,
    ),
    (
        "shell_physical_escaped",
        f'    steps:\n      - id: s\n        shell: "bash -\\x50 {{0}}"\n{MOVED}',
        READS_V,
    ),
    (
        "shell_physical_escaped_default",
        f'    defaults:\n      run: {{shell: "bash -\\x50 {{0}}"}}\n    steps:\n      - id: s\n{MOVED}',
        READS_V,
    ),
    (
        "shell_physical_folded",
        f"    steps:\n      - id: s\n        shell: >-\n          bash\n          -P {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_next_line",
        f"    steps:\n      - id: s\n        shell: bash\n          -P {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_from_expression",
        f"    steps:\n      - id: s\n        shell: ${{{{ matrix.shell }}}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_variable_of_step",
        f"    steps:\n      - id: s\n        env:\n          SHELLOPTS: physical\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_variable_of_workflow",
        f'    steps:\n      - id: s\n{MOVED}env:\n  "SHELL\\x4fPTS": physical\n',
        READS_V,
    ),
    (
        "shell_physical_off_again",
        f"    steps:\n      - id: s\n        shell: bash -P +P {{0}}\n{MOVED}",
        None,
    ),
    (
        "shell_physical_on_again",
        f"    steps:\n      - id: s\n        shell: bash +P -P {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_name_off_again",
        f"    steps:\n      - id: s\n        shell: bash -o physical +o physical {{0}}\n{MOVED}",
        None,
    ),
    (
        "shell_physical_after_plus",
        f"    steps:\n      - id: s\n        shell: bash +e -P {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_after_file",
        f"    steps:\n      - id: s\n        shell: bash --rcfile f -P {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_two_names",
        f"    steps:\n      - id: s\n        shell: bash -oO physical extglob {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_name_of_shopt",
        f"    steps:\n      - id: s\n        shell: bash -O extglob -eP {{0}}\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_in_command",
        f"    steps:\n      - id: s\n        shell: bash -c 'bash -P {{0}}'\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_folded_words",
        f"    steps:\n      - id: s\n        shell: >-\n          bash\n          {{0}}\n{MOVED}",
        None,
    ),
    (
        "shell_physical_beside_quoted_value",
        f'    defaults:\n      run: {{working-directory: "a, shell: bash", shell: "bash -P {{0}}"}}\n    steps:\n      - id: s\n{MOVED}',
        READS_V,
    ),
    (
        "shell_in_quoted_value",
        f'    defaults:\n      run: {{working-directory: "a, shell: bash -P x", "shell": bash}}\n    steps:\n      - id: s\n{MOVED}',
        None,
    ),
    (
        "shell_physical_variable_of_earlier_step",
        f"    steps:\n      - run: echo SHELLOPTS=physical >> $GITHUB_ENV\n      - id: s\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_variable_of_earlier_step_context",
        f"    steps:\n      - run: echo SHELLOPTS=physical >> ${{{{ github.env }}}}\n      - id: s\n{MOVED}",
        READS_V,
    ),
    (
        "shell_physical_variable_in_other_file",
        f"    steps:\n      - run: echo SHELLOPTS=physical >> $X\n      - id: s\n{MOVED}",
        None,
    ),
    (
        "shell_physical_variable_of_later_step",
        f"    steps:\n      - id: s\n{MOVED}      - run: echo SHELLOPTS=physical >> $GITHUB_ENV\n",
        None,
    ),
    (
        "script_physical_variable",
        "    env:\n      SHELLOPTS: physical\n    steps:\n      - id: s\n        run: |\n          mkdir -p r/s\n          ln -s r/s alias\n          bash scripts/moves.sh\n      - run: a ${{ steps.s.outputs.v }}\n",
        READS_V,
    ),
    (
        "script_physical_shell_of_step",
        "    defaults:\n      run:\n        shell: bash -P {0}\n    steps:\n      - id: s\n        run: |\n          mkdir -p r/s\n          ln -s r/s alias\n          bash scripts/moves.sh\n      - run: a ${{ steps.s.outputs.v }}\n",
        None,
    ),
    (
        "shell_physical_beside_uses",
        "    steps:\n      - id: s\n        uses: a/b@v1\n      - shell: bash -P {0}\n        run: a ${{ steps.s.outputs.v }}\n",
        None,
    ),
    (
        "index_then_read_then_string",
        "    steps:\n      - if: github.event['ref'] == steps.no.outputs.v || github.ref == 'x'\n        run: a\n",
        NO_STEP,
    ),
    (
        "string_then_read_then_string",
        "    steps:\n      - if: matrix['os'] == 'linux' && steps.no.outputs.v == 'true'\n        run: a\n",
        NO_STEP,
    ),
    (
        "index_read_then_string",
        "    steps:\n      - id: a\n        run: echo v=1 >> $GITHUB_OUTPUT\n      - if: steps['a'].outputs['v'] == '1'\n        run: a\n",
        None,
    ),
    (
        "mixed_case_step_id",
        "    steps:\n      - id: Aa\n        run: echo v=1 >> $GITHUB_OUTPUT\n      - run: a ${{ steps.aA.outputs.v }}\n",
        None,
    ),
    (
        "quoted_run_blank_is_not_its_mark",
        '    steps:\n      - id: s\n        run: "echo v=1 > \\"a\xa0b\\"\\necho w=1 > \\"a\\U000f0000\\U000f00a0b\\"\\ncat \\"a\\U000f0000\\U000f00a0b\\" >> $GITHUB_OUTPUT"\n      - run: a ${{ steps.s.outputs.v }}\n',
        READS_V,
    ),
    (
        "quoted_run_mark_is_not_two_marks",
        '    steps:\n      - id: s\n        run: "echo v=1 > \\"a\U000f0000b\\"\\necho w=1 > \\"a\\U000f0000\\U000f0000b\\"\\ncat \\"a\\U000f0000\\U000f0000b\\" >> $GITHUB_OUTPUT"\n      - run: a ${{ steps.s.outputs.v }}\n',
        READS_V,
    ),
    (
        "quoted_run_blank_and_its_escape",
        '    steps:\n      - id: s\n        run: "echo v=1 > \\"a\xa0b\\"\\necho w=1 > \\"other\\"\\ncat \\"a\\u00a0b\\" >> $GITHUB_OUTPUT"\n      - run: a ${{ steps.s.outputs.v }}\n',
        None,
    ),
    (
        "quoted_run_mark_and_its_escape",
        '    steps:\n      - id: s\n        run: "echo v=1 > \\"a\\U000f0000b\\"\\necho w=1 > \\"other\\"\\ncat \\"a\U000f0000b\\" >> $GITHUB_OUTPUT"\n      - run: a ${{ steps.s.outputs.v }}\n',
        None,
    ),
    (
        "wide_blank_in_python_text",
        "    steps:\n      - id: s\n        run: |\n          python3 - <<'E' >> $GITHUB_OUTPUT\n"
        "          print('\u00a0v=1'.strip())\n          E\n      - run: a ${{ steps.s.outputs.v }}\n",
        None,
    ),
    (
        "wide_blank_before_hash",
        "    steps:\n      - id: a\n        run: echo \u00a0#; echo v=1 >> $GITHUB_OUTPUT\n      - run: a ${{ steps.a.outputs.v }}\n",
        None,
    ),
    (
        "blank_before_hash",
        "    steps:\n      - id: a\n        run: echo #; echo v=1 >> $GITHUB_OUTPUT\n      - run: a ${{ steps.a.outputs.v }}\n",
        READS_V.replace("steps.s", "steps.a"),
    ),
    (
        "braces_outside_expression",
        '    steps:\n      - run: echo \'{"a":{"b":1}}\' ${{ github.sha }}\n',
        None,
    ),
    (
        "braces_in_string",
        "    steps:\n      - run: a ${{ format('}}', steps.no.outputs.v) }} b\n",
        NO_STEP,
    ),
    (
        "open_expression",
        "    steps:\n      - run: a ${{ github.sha }} ${{ steps.no\n",
        "unclosed '${{' expression",
    ),
    (
        "comment_below_run",
        "    steps:\n      - run: make\n          # comment\n",
        None,
    ),
    (
        "text_below_run_comment",
        "    steps:\n      - run: make\n          # comment\n          all\n",
        "multi-line plain 'run:' is not supported",
    ),
    (
        "if_double_quoted",
        "    steps:\n      - if: \"steps.no.outputs.v == '1'\"\n        run: a\n",
        NO_STEP,
    ),
    (
        "if_single_quoted",
        "    steps:\n      - if: 'steps.no.outputs.v == ''1'''\n        run: a\n",
        NO_STEP,
    ),
    (
        "if_text_after_expression",
        "    steps:\n      - if: my${{ 1 }}steps.no.outputs.v == '1'\n        run: a\n",
        NO_STEP,
    ),
    (
        "job_if_quoted",
        "    if: \"steps.no.outputs.v == '1'\"\n    steps:\n      - run: a\n",
        NO_STEP,
    ),
    (
        "upper_case_context",
        "    steps:\n      - run: a ${{ STEPS.no.Outputs.v }}\n",
        NO_STEP,
    ),
    (
        "run_over_two_lines",
        "    steps:\n      - run: a\n          b\n",
        ":7: multi-line plain 'run:'",
    ),
    (
        "name_in_quoted_text",
        "    steps:\n      - run: a ${{ 'steps.no.outputs.v' }}\n",
        None,
    ),
    (
        "folded_expression",
        "    steps:\n      - env:\n          A: >-\n            ${{ github.sha ||\n"
        "            github.run_id }}\n        run: a\n",
        None,
    ),
    (
        "folded_expression_reads_step",
        "    steps:\n      - env:\n          A: >-\n            ${{ github.sha ||\n"
        "            steps.no.outputs.v }}\n        run: a\n",
        NO_STEP,
    ),
    (
        "literal_expression_reads_step",
        "    steps:\n      - run: |\n          a ${{ github.sha ||\n"
        "          steps.no.outputs.v }}\n",
        NO_STEP,
    ),
    (
        "folded_expression_then_step",
        "    steps:\n      - run: |\n          a ${{ github.sha ||\n"
        "          github.run_id }}\n          b ${{ steps.no.outputs.v }}\n",
        f":10: {NO_STEP}",
    ),
    (
        "folded_expression_never_closed",
        "    steps:\n      - run: |\n          a ${{ github.sha ||\n"
        "          github.run_id\n",
        ":8: unclosed",
    ),
    (
        "expression_opens_on_a_joined_line",
        "    steps:\n      - run: |\n          a ${{ github.sha ||\n"
        "          github.run_id }} ${{ steps.no.outputs.v }}\n",
        f":9: {NO_STEP}",
    ),
    (
        "folded_expression_opens_on_a_joined_line",
        "    steps:\n      - env:\n          A: >-\n            ${{ github.sha ||\n"
        "            github.run_id }} ${{ steps.no.outputs.v }}\n        run: a\n",
        f":10: {NO_STEP}",
    ),
    (
        "second_expression_never_closed",
        "    steps:\n      - run: |\n          a ${{ github.sha ||\n"
        "          github.run_id }} ${{ github.ref\n",
        ":9: unclosed",
    ),
    (
        "bare_if_text_after_a_joined_expression",
        "    steps:\n      - if: |\n          ${{ github.sha ||\n"
        "          github.run_id }} && steps.no.outputs.v == '1'\n        run: a\n",
        f":9: {NO_STEP}",
    ),
    (
        "bare_if_text_after_a_string_over_two_lines",
        "    steps:\n      - if: |\n          ${{ github.sha == 'a\n"
        "          b' }} && steps[github.x].outputs.v\n        run: a\n",
        ":9: unsupported dynamic",
    ),
    (
        "bare_if_text_on_one_line",
        "    steps:\n      - if: ${{ github.sha }} && steps.no.outputs.v == '1'\n"
        "        run: a\n",
        f":7: {NO_STEP}",
    ),
    (
        "reference_after_a_string_over_two_lines",
        "    steps:\n      - run: |\n          ${{ github.sha == 'a\n"
        "          b' && steps.no.outputs.v }}\n",
        f":9: {NO_STEP}",
    ),
    (
        "dynamic_reference_after_a_reference_over_two_lines",
        "    steps:\n      - id: x\n        run: |\n          v=1\n"
        "          ${{ steps['no'\n          ].outputs.v &&\n"
        "          steps[github.x].outputs.v }}\n",
        ":12: unsupported dynamic",
    ),
    (
        "escaped_newline_is_not_a_line",
        '    steps:\n      - run: "a\\n${{ steps.no.outputs.v }}"\n',
        f":7: {NO_STEP}",
    ),
    (
        "escaped_newline_never_closed",
        '    steps:\n      - run: "a\\n${{ steps.no.outputs.v"\n',
        ":7: unclosed",
    ),
    (
        "unclosed_expression",
        "    steps:\n      - run: a ${{ steps.no.outputs.v\n",
        ":7: unclosed",
    ),
    (
        "missing_local_action",
        "    steps:\n      - id: s\n        uses: ./gone\n"
        "      - run: a ${{ steps.s.outputs.v }}\n",
        "local action './gone' has no action.yml in this checkout",
    ),
    (
        "local_action_of_other_checkout",
        "    steps:\n      - id: s\n        uses: ./other/.github/actions/a\n"
        "      - run: a ${{ steps.s.outputs.v }}\n",
        "local action './other/.github/actions/a' has no action.yml in this checkout",
    ),
    (
        "outside_action_not_read",
        "    steps:\n      - uses: ./../out\n",
        ":7: local action './../out' is outside the repository",
    ),
    (
        "outside_action_through_directory",
        "    steps:\n      - uses: ./a/../../out\n",
        ":7: local action './a/../../out' is outside the repository",
    ),
    (
        "inside_action_through_directory",
        "    steps:\n      - uses: ./a/../b\n",
        None,
    ),
    ("alias_list_item", "    needs:\n      - *x\n", ":7: YAML anchors"),
    ("anchor", "    steps:\n      - run: &x a\n", ":7: YAML anchors"),
    ("alias", "    steps:\n      - run: *x\n", ":7: YAML anchors"),
    ("tag", "    steps:\n      - run: !!str a\n", ":7: YAML anchors"),
    (
        "anchor_on_own_line",
        "    env:\n      &x\n      A: 1\n    steps:\n      - run: a\n",
        ":7: YAML anchors",
    ),
    (
        "merge_key",
        "    env:\n      <<: x\n    steps:\n      - run: a\n",
        ":7: unsupported YAML",
    ),
    (
        "expression_key",
        "    env:\n      ${{ steps.no.outputs.v }}: 1\n    steps:\n      - run: a\n",
        ":7: an expression as",
    ),
    ("tab_indentation", "    steps:\n\t- run: a\n", ":7: tab indentation"),
    (
        "tab_in_block",
        "    steps:\n      - run: |\n\t\ta\n",
        ":8: tab indentation in block",
    ),
    (
        "second_document",
        "    steps:\n      - run: a\n---\n",
        ":8: multiple YAML documents",
    ),
    (
        "block_header",
        "    steps:\n      - run: |2\n          a\n",
        ":7: unsupported block scalar",
    ),
    (
        "duplicate_step_id",
        "    steps:\n      - id: s\n        run: a\n      - id: S\n        run: a\n",
        ":9: duplicate step id",
    ),
    (
        "duplicate_job",
        "    steps:\n      - run: a\n  b:\n    steps:\n      - run: a\n",
        ":8: duplicate job",
    ),
    (
        "flow_with",
        "    steps:\n      - uses: o/r@v\n        with: {a: b}\n",
        ":8: flow-style 'with:'",
    ),
    (
        "flow_env",
        "    steps:\n      - run: a\n        env: {a: b}\n",
        ":8: flow-style 'env:'",
    ),
    (
        "flow_outputs",
        "    outputs: {a: b}\n    steps:\n      - run: a\n",
        ":6: flow-style outputs",
    ),
    ("flow_steps", "    steps: [{run: a}]\n", ":6: flow-style steps"),
    (
        "dynamic_id",
        "    steps:\n      - id: ${{ x }}\n        run: a\n",
        ":7: invalid or dynamic step id",
    ),
    ("empty_uses", "    steps:\n      - uses:\n", ":7: invalid or dynamic uses"),
    ("empty_run", "    steps:\n      - run:\n", ":7: empty 'run:'"),
    (
        "run_and_uses",
        "    steps:\n      - run: a\n        uses: o/r@v\n",
        ":7: step must define exactly one",
    ),
    ("no_steps", "    steps:\n", ":6: 'steps:' contains no steps"),
    (
        "clean_environment_url",
        "    environment:\n      name: e\n      url: ${{ steps.S.outputs.v }}\n"
        '    steps:\n      - id: s\n        run: "echo \\"v=1\\" >> $GITHUB_OUTPUT"\n',
        None,
    ),
)
# Whole workflow files, and the finding each must give.
WORKFLOW_CASES: tuple[tuple[str, str, str], ...] = (
    (
        "top_level_reference",
        "env:\n  A: ${{ steps.no.outputs.v }}\n"
        + JOB_HEAD
        + "    steps:\n      - run: a\n",
        "step 'no' is not defined in workflow top level",
    ),
    ("no_jobs", "name: T\n", "no top-level 'jobs:' mapping"),
)
ACTION_CASES: tuple[tuple[str, str, str | None], ...] = (
    ("runtime", "name: A\nruns:\n  using: perl\n", "unsupported action runtime 'perl'"),
    ("no_using", "name: A\nruns:\n  main: x.js\n", "action 'runs:' lacks 'using:'"),
    ("no_steps", "name: A\nruns:\n  using: composite\n", "lacks 'steps:'"),
    ("no_runs", "name: A\n", "no top-level 'runs:' mapping"),
    (
        "wide_blank_before_hash",
        "name: A\nruns:\n  using: composite\n  steps:\n    - id: s\n      shell: bash\n      run: echo \u00a0#; echo v=1 >> $GITHUB_OUTPUT\n    - shell: bash\n      run: a ${{ steps.s.outputs.v }}\n",
        None,
    ),
)


def write_finding(name: str, writes: bool) -> str | None:
    """Return the finding that the case NAME must give, None when it WRITES."""
    if writes:
        return None
    return NOT_READ if name in NOT_READ_CASES else READS_V


def table_cases() -> list[tuple[str, dict[str, str], str, str | None]]:
    """Return the write, YAML, workflow and action tables in the form of SELF_TEST_CASES."""
    target = ".github/workflows/w.yml"
    found: list[tuple[str, dict[str, str], str, str | None]] = []
    for name, script, writes in WRITE_CASES:
        run = "".join(f"          {line}\n" for line in script.splitlines())
        text = (
            f"{JOB_HEAD}    steps:\n      - id: s\n        run: |\n{run}"
            "      - run: echo ${{ steps.s.outputs.v }}\n"
        )
        tree = {**WRITE_CASE_SCRIPTS, target: text}
        found.append((f"write_{name}", tree, target, write_finding(name, writes)))
    for name, body, expected in YAML_CASES:
        tree = {**WRITE_CASE_SCRIPTS, target: JOB_HEAD + body}
        found.append((f"yaml_{name}", tree, target, expected))
    for name, text, expected in WORKFLOW_CASES:
        found.append((f"workflow_{name}", {target: text}, target, expected))
    for name, text, expected in ACTION_CASES:
        found.append((f"action_{name}", {"action.yml": text}, "action.yml", expected))
    return found


def directory_cases() -> list[tuple[str, dict[str, str], str, str | None]]:
    """Return DIRECTORY_CASES in the form of SELF_TEST_CASES."""
    target = ".github/workflows/w.yml"
    found: list[tuple[str, dict[str, str], str, str | None]] = []
    for name, workflow, job, step, script, writes in DIRECTORY_CASES:
        top = f"defaults:\n  run:\n    working-directory: {workflow}\n"
        inner = f"    defaults:\n      run: {{shell: bash, working-directory: {job}}}\n"
        text = (
            (top if workflow else "")
            + JOB_HEAD
            + (inner if job else "")
            + f"    steps:\n      - id: s\n        run: python3 {script}\n"
            + (f"        working-directory: {step}\n" if step else "")
            + "      - run: echo ${{ steps.s.outputs.v }}\n"
        )
        tree = {**WRITE_CASE_SCRIPTS, target: text}
        expected = write_finding(name, writes)
        found.append((f"directory_{name}", tree, target, expected))
    text = (
        JOB_HEAD
        + "    defaults:\n      run:\n        shell: bash\n    steps:\n"
        + "      - run: true\n        working-directory: other\n"
        + "      - id: s\n        run: python3 scripts/writes.py\n"
        + "      - run: echo ${{ steps.s.outputs.v }}\n"
    )
    tree = {**WRITE_CASE_SCRIPTS, target: text}
    found.append(("directory_of_other_step", tree, target, None))
    flows = {
        "flow_lines": "      run: {\n        shell: bash,\n        working-directory: scripts}\n",
        "flow_before_block": "      x: {y: z}\n      run:\n        working-directory: a,b\n",
        "flow_json": '      run: {"shell":"bash","working-directory":"scripts"}\n',
        "flow_comment": (
            "      run: {shell: bash,  # it's, {\n"
            "        name: 'x #, y', working-directory: scripts}\n"
        ),
        "flow_next_line": "      run:\n        {shell: bash, working-directory: scripts}\n",
        "flow_wide_blank": "      run: {shell: a\u00a0#, working-directory: scripts}\n",
    }
    for name, block in flows.items():
        text = (
            f"defaults:\n{block}{JOB_HEAD}    steps:\n"
            + "      - id: s\n        run: python3 writes.py\n"
            + "      - run: echo ${{ steps.s.outputs.v }}\n"
        )
        tree = {**WRITE_CASE_SCRIPTS, target: text}
        found.append((f"directory_{name}", tree, target, None))
    return found


def key_failures() -> list[str]:
    """Check keys that use a variable twice, and the limit on their spellings."""
    place = Place(ROOT)
    failures = [
        f"repeated variable, output {name}: expected {want}"
        for name, want in KEY_CASES.items()
        if step_writes_output(KEY_SCRIPT, name, place) != want
    ]
    if not step_writes_output(PAIR_SCRIPT, "xy", place):
        failures.append("a key of two variables must be read")
    names = "abcdefgh"
    lines = "".join(f"{n}={'v' * size}\n" for n in names for size in range(1, 9))
    key = "".join(f"${n}" for n in names) * 2
    if step_writes_output(f'{lines}echo "{key}=1"' + OUT, "v" * 40, place):
        failures.append("a key with too many spellings must be reported")
    return failures


def python_failures() -> list[str]:
    """Run PYTHON_CASES and the Python tables of step_output_cases."""
    cases = [
        *PYTHON_CASES,
        *((s, s, True, True) for s in step_output_cases.PRINTED_KEYS),
        *((s, s, True, False) for s in step_output_cases.PRINTED_OTHER),
        *((s, OPENED + s, False, True) for s in step_output_cases.FILE_KEYS),
        *((s, OPENED + s, False, False) for s in step_output_cases.FILE_OTHER),
    ]
    return [
        f"python {name}: expected {want}"
        for name, source, redirected, want in cases
        if python_writes(source, "v", redirected=redirected) != want
    ]


def shell_failures() -> list[str]:
    """Run the shell tables of step_output_cases."""
    cases = [(script, True) for script in step_output_cases.SHELL_KEYS]
    cases += [(script, False) for script in step_output_cases.SHELL_OTHER]
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "scripts").mkdir()
        for rel, content in WRITE_CASE_SCRIPTS.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(content, encoding="utf-8")
        return [
            f"shell {script}: expected {want}"
            for script, want in cases
            if step_writes_output(script, "v", Place(root)) != want
        ]


def outside_yaml_failures() -> list[str]:
    """Check that no link or path leads the scan to YAML outside the repository."""
    action = (
        "name: A\noutputs:\n  v:\n    value: 1\n"
        "runs:\n  using: composite\n  steps:\n    - run: a\n      shell: bash\n"
    )
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp) / "repository"
        root.mkdir()
        (root / "in").mkdir()
        (root.parent / "out").mkdir()
        for place in (root / "in", root.parent / "out"):
            (place / "action.yml").write_text(action, encoding="utf-8")
        wanted = {"./in": None, "./../out": "outside the repository"}
        link = root / "link"
        try:
            link.symlink_to(root.parent / "out", target_is_directory=True)
        except OSError:
            print("step-outputs self-test: no symbolic links here, link cases skipped")
        else:
            wanted["./link"] = "outside the repository"
            for limited in (True, False):
                got = check_files([link / "action.yml"], root, tracked=limited)
                if any("outside the repository" in item for item in got) != limited:
                    failures.append(f"linked file, tracked {limited}: got {got}")
        for target, want in wanted.items():
            error = resolve_local_action_outputs(target, root, {})[1]
            if (error is None) != (want is None) or (want or "") not in (error or ""):
                failures.append(f"local action {target}: got {error}")
    return failures


def outside_script_failures() -> list[str]:
    """Check that a script outside the repository is not read."""
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp) / "repository"
        root.mkdir()
        (root.parent / "x.py").write_text(
            WRITE_CASE_SCRIPTS["scripts/writes.py"], encoding="utf-8"
        )
        return [
            f"script {script} from {directory!r} is outside the repository"
            for script, directory in (("../x.py", ""), ("x.py", ".."))
            if step_writes_output(f"python3 {script}\n", "v", Place(root, directory))
        ]


def open_expression_failures() -> list[str]:
    """Check that many spans without an end are read once, not once per span."""
    text = "${{ " * 20000
    found = line_output_refs(text, 1, "x", None)
    wanted: tuple[list[OutputRef], list[str]] = ([], ["x:1: unclosed '${{' expression"])
    return [] if found == wanted else [f"open expressions: got {found}"]


def many_variable_failures() -> list[str]:
    """Check that a key made of many variables is matched without listing every value."""
    names = "abcdefghijklmnop"
    values = "".join(f"{name}={digit}\n" for name in names for digit in range(8))
    key = "".join(f"${{{name}}}" for name in names)
    script = f'{values}echo "{key}=1"' + OUT
    wanted = {
        "7" * len(names): True,
        "8" * len(names): False,
        "7" * (len(names) + 1): False,
    }
    return [
        f"many variables, output {name}: expected {want}"
        for name, want in wanted.items()
        if step_writes_output(script, name, Place(ROOT)) != want
    ]


def scanned_file_failures() -> list[str]:
    """Check which paths the default scan picks up."""
    root = pathlib.Path("/r")
    wanted = {
        ".github/workflows/a.yml": True,
        ".github/workflows/a.txt": False,
        ".github/actions/a/b/action.yaml": True,
        "action.yml": True,
        "docs/a.yml": False,
    }
    return [
        f"scanned file {rel}: expected {want}"
        for rel, want in wanted.items()
        if is_scanned_file(root / rel, root) != want
    ]


def flow_directory_failures() -> list[str]:
    """Check values that no portable folder name can plant."""
    wanted = {
        r'run: {working-directory: "a\"b, c"}': 'a"b, c',
        "run: {working-directory: 'a''b, c'}": "a'b, c",
        r'run: {working-directory: "a\\", shell: bash}': "a\\",
    }
    return [
        f"flow directory {line}: got {default_setting([line], 0, 0, 'working-directory')!r}"
        for line, value in wanted.items()
        if default_setting([line], 0, 0, "working-directory") != value
    ]


def shown_path_failures() -> list[str]:
    """Check that a finding names a file the same way on Windows and elsewhere."""
    windows, posix = pathlib.PureWindowsPath, pathlib.PurePosixPath
    wanted = [
        (windows("D:/a/r/.github/workflows/w.yml"), windows("D:/a/r")),
        (posix("/a/r/.github/workflows/w.yml"), posix("/a/r")),
    ]
    failures = [
        f"shown path {path}: got {shown_path(path, root)}"
        for path, root in wanted
        if shown_path(path, root) != ".github/workflows/w.yml"
    ]
    if shown_path(windows("C:\\x\\w.yml"), windows("D:/a/r")) != "C:/x/w.yml":
        failures.append("shown path outside the repository")
    return failures


def run_self_test() -> int:
    """Run planted bad and clean cases in temporary directories."""
    failures = [
        *scanned_file_failures(),
        *shown_path_failures(),
        *flow_directory_failures(),
        *many_variable_failures(),
        *key_failures(),
        *open_expression_failures(),
        *outside_script_failures(),
        *outside_yaml_failures(),
        *python_failures(),
        *shell_failures(),
    ]
    cases = [*SELF_TEST_CASES, *table_cases(), *directory_cases()]
    for name, tree, target_rel, expected in cases:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for rel, content in tree.items():
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            got = check_files([root / target_rel], root)
            if expected is None and got:
                failures.append(f"{name}: expected 0 findings, got {got}")
            elif expected is not None and not any(expected in item for item in got):
                failures.append(f"{name}: expected {expected!r}, got {got}")
    if "cannot read" not in "\n".join(check_files([_SCRIPTS_DIR], ROOT)):
        failures.append("unreadable: missing read diagnostic for a directory")
    for failure in failures:
        print(f"FAIL self-test {failure}", file=sys.stderr)
    if failures:
        return 1
    count = len(cases) + 10 + len(KEY_CASES) + len(PYTHON_CASES)
    count += step_output_cases.count()
    print(f"step-outputs self-test: {count} cases ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Check named workflow/action files or tracked defaults, or run self-test."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--self-test", action="store_true", help="run the planted cases"
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=pathlib.Path,
        help="workflow or action YAML files to check (default: tracked .github workflows and actions)",
    )
    args = parse_mixed_args(parser, argv)
    if args.self_test:
        return run_self_test()
    try:
        files = args.paths or tracked_python.require_files(
            [
                path
                for path in tracked_python.tracked_files(ROOT)
                if is_scanned_file(path, ROOT)
            ],
            "tracked workflow and composite-action files",
        )
    except RuntimeError as exc:
        print(f"step-outputs: {exc}", file=sys.stderr)
        return 2
    findings = check_files(files, ROOT, tracked=not args.paths)
    for finding in findings:
        print(finding)
    if findings:
        return 1
    print(f"step-outputs: {len(files)} files ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
