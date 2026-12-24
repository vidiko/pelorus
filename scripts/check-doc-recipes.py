#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Fail when a documented ffmpeg recipe breaks the zero-copy contract.

Scope: every fenced code block in README.md and docs/**/*.md that holds an
``ffmpeg`` command. A command is the ``ffmpeg`` line plus its continuation lines
(a trailing backslash or an open double quote). Rules:

  hw-hwdownload   a recipe whose video encoder is a hardware encoder (*_nvenc,
                  *_qsv, *_vaapi, *_vulkan, *_amf, ...) must not contain
                  ``hwdownload``: the frame would round-trip through system
                  memory (research 0172, hop matrix).
  sw-label        a recipe whose video encoder is a software encoder may use
                  ``hwdownload`` only when a ``#`` comment in the same code
                  block says it is ``inherent``.
  unknown-encoder a recipe with ``hwdownload`` and a video encoder that is in
                  neither list is refused, so a new encoder cannot slip past
                  the two rules above.
  retained-table  the table after the line ``<!-- gate: retained-frames -->``
                  lists, per filter, the frames it keeps (default and
                  maximum); both numbers must equal the ones computed from
                  libpelorus/include/pelorus/denoise.h and the filter sources
                  under ffmpeg-patches/files/.
  extra-hw-frames a recipe that chains ``pelorus_mc_vulkan`` or
                  ``pelorus_denoise_vulkan`` behind a hardware decoder
                  (``-hwaccel``) must set ``-extra_hw_frames N`` with N at
                  least the frames its filters keep. ffmpeg applies both flags
                  to the next ``-i``, so next to such a filter the gate refuses
                  them (exit 2) after the first input or with several inputs.
                  ``-hwaccel none`` keeps no hardware frames, so it is
                  refused only after the last input. A code block that names
                  ffmpeg and such a filter or flag must hold no < or >, not
                  even in a comment (exit 2): a redirection can change the
                  words ffmpeg gets or hide the command from the gate.
                  BLOCK_EXEMPTIONS lists the blocks that may, by content.

Exit 0 clean, 1 findings, 2 the gate could not run (missing source, unreadable
constant).

    python3 -I scripts/check-doc-recipes.py [--root D] [--disable RULE]
    python3 -I scripts/check-doc-recipes.py --self-test
"""

import argparse
import datetime
import hashlib
import re
import shlex
import sys
import tempfile
from pathlib import Path

# Declared exceptions: one file, one rule, a reason and an expiry. An expired
# exception no longer suppresses its finding, so the file fails like any other.
EXCEPTIONS = (
    ("docs/adr/0125-anime-tune.md", "hw-hwdownload", datetime.date(2027, 4, 10),
     "Accepted ADR, body frozen; docs/usage/anime.md carries the current recipe"),
    ("docs/research/0229-tester-vendor-images.md", "hw-hwdownload", datetime.date(2027, 4, 10),
     "reproduces a measured failure of that exact command; changing it would falsify the record"),
    ("docs/development/bench-results.md", "hw-hwdownload", datetime.date(2027, 2, 16),
     "category D: v0.20 records the commands scripts/bench/run-bench.py ran for #300; the measured"
     " deband arm downloads before hevc_nvenc, and changing it would falsify the record"),
)

# Code blocks that may hold a < or > next to a frame-budget recipe: file, SHA-256
# of the block's lines joined by newlines, expiry, reason. The exemption covers
# that text only: once the block or its file is gone, the gate stops (exit 2).
BLOCK_EXEMPTIONS = (
    (
        "docs/adr/0191-nvenc-hop-derived-vulkan-device.md",
        "40b8c5701e13ab706aaf9eddd347c6a487f21c7e5ffa02b967d1ce50ff8a5fbb",
        datetime.date(2027, 4, 23),
        "category D: Accepted ADR, body frozen; <filters> is a placeholder inside"
        " double quotes, so bash sees no redirection",
    ),
)

RULES = ("hw-hwdownload", "sw-label", "unknown-encoder", "retained-table", "extra-hw-frames")

HW_SUFFIXES = ("_nvenc", "_qsv", "_vaapi", "_vulkan", "_amf", "_videotoolbox", "_mf",
               "_v4l2m2m", "_omx", "_rkmpp", "_cuvid")
SW_ENCODERS = {
    "libx264", "libx264rgb", "libx265", "libaom-av1", "libsvtav1", "librav1e",
    "libvpx", "libvpx-vp9", "libvvenc", "libxvid", "libopenh264", "libkvazaar",
    "ffv1", "rawvideo", "mpeg4", "prores_ks", "png", "mjpeg", "utvideo", "huffyuv",
}
DENOISE_HEADER = "libpelorus/include/pelorus/denoise.h"
DENOISE_SRC = "ffmpeg-patches/files/vf_pelorus_denoise_vulkan.c"
MC_SRC = "ffmpeg-patches/files/vf_pelorus_mc_vulkan.c"
TABLE_MARK = "<!-- gate: retained-frames -->"

ENCODER_RE = re.compile(r"(?:^|\s)-(?:c:v(?::\d+)?|codec:v(?::\d+)?|vcodec)\s+(\S+)")
# A fence opener: its indentation and its marker. Text after backticks holds no
# backtick; otherwise the line is inline code.
FENCE_RE = re.compile(r"^(\s*)(`{3,}(?=[^`]*$)|~{3,})")


class GateError(Exception):
    """The gate could not evaluate its input (exit 2)."""


def classify(encoder):
    if encoder.endswith(HW_SUFFIXES):
        return "hw"
    if encoder in SW_ENCODERS:
        return "sw"
    return "unknown"


def shell_scan(text):
    """Read ``text`` as sh does: (where a comment starts or len(text), the quote
    still open at the end or "", whether the last character is escaped). A
    comment starts at a # that begins a word outside quotes and is not escaped;
    a backslash outside single quotes escapes the next character."""
    quote, escaped, word_start = "", False, True
    for i, ch in enumerate(text):
        if escaped:
            escaped, word_start = False, False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote, word_start = ch, False
        elif ch == "#" and word_start:
            return i, "", False
        else:
            word_start = ch.isspace()
    return len(text), quote, escaped


def strip_comment(line):
    """Drop a trailing shell comment (see shell_scan)."""
    return line[: shell_scan(line)[0]]


def is_ffmpeg_start(line):
    words = strip_comment(line).split()
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
        words.pop(0)
    return bool(words) and words[0] == "ffmpeg"


def indentation(line):
    """The columns of whitespace before the text of ``line``."""
    text = line.expandtabs(4)
    return len(text) - len(text.lstrip())


def closes_fence(line, opener):
    """Whether ``line`` closes the fence that ``opener``, a FENCE_RE match,
    opened: True, False, or None when that depends on the list around the fence.
    A closer has the same character, at least as many of them and nothing after
    them. Markdown allows opener and closer up to three columns each past the
    text of their container: the document at column 0 or a list item, whose text
    starts at column 2 or later. A line with text left of that column ends the
    list item and the fence with it. The gate does not read lists, so it asks
    for each column that fits the opener and answers only if all agree."""
    mark = line.strip()
    if not mark:
        return False
    marker = len(mark) >= len(opener.group(2)) and set(mark) == {opener.group(2)[0]}
    indent, depth = indentation(line), indentation(opener.string)
    answers = {
        None if indent < column else marker and indent <= column + 3
        for column in range(max(0, depth - 3), depth + 1)
        if column != 1
    }
    return answers.pop() if len(answers) == 1 else None


def fences(path, lines):
    """Yield (index of the first line, index after the last) of each fence's text."""
    i = 0
    while i < len(lines):
        opener = FENCE_RE.match(lines[i])
        if not opener:
            i += 1
            continue
        j = i + 1
        while j < len(lines):
            closed = closes_fence(lines[j], opener)
            if closed is None:
                raise GateError(
                    "%s:%d: it depends on the list around it whether this line ends"
                    " the code block opened on line %d; indent the line at least as"
                    " far as the opening fence, and the closing fence the same"
                    % (path, j + 1, i + 1)
                )
            if closed:
                break
            j += 1
        yield i + 1, j
        i = j + 1


def split_blocks(path, text):
    """Yield (comment_text, [(first_line_no, command_text, [line_nos])]) per fence."""
    lines = text.splitlines()
    for start, end in fences(path, lines):
        yield parse_block(lines, start, end)


def parse_block(lines, start, end):
    comments = []
    commands = []
    k = start
    while k < end:
        raw = lines[k]
        if raw.lstrip().startswith("#"):
            comments.append(raw.lstrip()[1:])
            k += 1
            continue
        if "#" in raw and not raw.lstrip().startswith("#"):
            tail = raw[len(strip_comment(raw)) :]
            if tail.strip().startswith("#"):
                comments.append(tail.strip()[1:])
        if not is_ffmpeg_start(raw):
            k += 1
            continue
        text, nos = "", []
        while k < end:
            text += lines[k].rstrip()
            nos.append(k + 1)
            k += 1
            # As sh does: a backslash-newline joins with nothing, a newline
            # inside quotes stays, and a comment ends the command.
            cut, quote, escaped = shell_scan(text)
            if escaped:
                text = text[:-1]
            elif quote:
                text += "\n"
            else:
                text = text[:cut]
                break
        commands.append((nos[0], text, nos))
    return " ".join(comments), commands


def find_line(nos, lines_text, needle):
    """Line number inside a command that holds ``needle`` (first), else the first."""
    for no in nos:
        if needle in lines_text[no - 1]:
            return no
    return nos[0]


# A link label such as [in]; FFmpeg reads it up to the closing bracket, so it
# may hold a comma or semicolon.
LABEL_RE = re.compile(r"\[[^\]]*\]")

# The gate reads a command only when bash would read it as the plain words
# shlex.split returns. Outside quotes a character must be in this allow-list
# (refuse_shell_forms handles operators and redirections); inside double quotes
# $, ` and ! stay refused, since bash expands them there. Everything else,
# such as expansions, globs, braces, history and process substitution, is a
# form the gate cannot read, and the command is refused.
PLAIN_UNQUOTED = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 \t\n_-.,:/=+@%^#"
)
EXPANDED_IN_DOUBLE_QUOTES = frozenset("$`!")
BUDGET_FLAGS = ("-hwaccel", "-extra_hw_frames")
FRAME_FILTERS = ("pelorus_mc_vulkan", "pelorus_denoise_vulkan")
# FFmpeg reads the value of -/option, and the graph of -filter_script and
# -filter_complex_script, from a file the gate does not open.
FILE_OPTION_RE = re.compile(r"-/.+|-[a-z_]+_script([:<>&].*)?")
# File options whose value is known to hold no filtergraph. This is an allow-list,
# so an option that is not in it is refused.
PLAIN_FILE_OPTION_RE = re.compile(r"-/metadata(:.*)?")


def shell_forms(command):
    """(refused, operator, redirected): characters of `command` that make it
    more than plain shell words, the index of its first unquoted command
    operator (; | &, but not that of &>), or None, and whether an unquoted <
    or > comes before that operator."""
    refused, operator, redirected, quote, i = [], None, False, None, 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            quote = None if ch == "'" else quote
        elif ch == "\\":
            i += 1
        elif quote == '"':
            if ch in EXPANDED_IN_DOUBLE_QUOTES:
                refused.append(ch)
            quote = None if ch == '"' else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "<>":
            redirected = redirected or operator is None
        elif ch in ";|&":
            if operator is None and command[i : i + 2] != "&>":
                operator = i
        elif ch not in PLAIN_UNQUOTED:
            refused.append(ch)
        i += 1
    return refused, operator, redirected


def refuse_shell_forms(command, name):
    """Refuse a command that is not plain shell words, even one that names no
    filter, since an expansion can hold one. Refuse a command that uses the
    filter or a budget flag and redirects before its command operator, since
    bash removes the redirection from the words ffmpeg receives, and one that
    uses the filter and has it or a budget flag after the operator, since bash
    runs that part as a separate command."""
    refused, operator, redirected = shell_forms(command)
    if refused:
        raise GateError(
            "%r is not part of a plain shell word; write the command plainly"
            % "".join(sorted(set(refused)))
        )
    plain = re.sub(r"[\s\\'\"]", "", command)
    if redirected and any(word in plain for word in (name, *BUDGET_FLAGS)):
        raise GateError(
            "a redirection changes the words ffmpeg receives; leave out < and >"
        )
    tail = command[operator:] if operator is not None else ""
    plain_tail = re.sub(r"[\s\\'\"]", "", tail)
    if name in plain_tail or (
        name in plain and any(flag in plain_tail for flag in BUDGET_FLAGS)
    ):
        raise GateError(
            "a command operator splits a %s command; give one command" % name
        )


def expired(expiry, today):
    """Whether an entry has run out: its expiry date is the last day it holds."""
    return today > expiry


def exempt_digests(path, today, table):
    """The digests ``table`` exempts in ``path``; an expired entry stops the gate."""
    entries = [entry for entry in table if entry[0] == path]
    for _, _, expiry, reason in entries:
        if expired(expiry, today):
            raise GateError(
                "%s: block exemption expired %s: %s" % (path, expiry, reason)
            )
    return {digest for _, digest, _, _ in entries}


def refuse_redirected_blocks(path, text, today=None, table=BLOCK_EXEMPTIONS):
    """Refuse a fence that holds ffmpeg, a frame-keeping filter or a budget flag,
    and a < or > anywhere, comments included. bash allows redirections in too
    many places to list, and each can change the words ffmpeg receives or keep
    the command from being read. The words are looked for once quotes, escapes
    and whitespace are gone, so the rule does not depend on how the gate splits
    a block into commands. It refuses harmless blocks too, such as one with an
    arrow in a comment. ``table`` exempts single blocks by content; an entry that
    matches no block of its file is refused as well."""
    lines = text.splitlines()
    unused = exempt = exempt_digests(path, today or datetime.date.today(), table)
    for start, end in fences(path, lines):
        digest = hashlib.sha256("\n".join(lines[start:end]).encode()).hexdigest()
        if digest in exempt:
            unused = unused - {digest}
            continue
        plain = re.sub(r"[\s\\'\"]", "", "".join(lines[start:end]))
        marked = [at + 1 for at in range(start, end) if re.search(r"[<>]", lines[at])]
        if (
            marked
            and "ffmpeg" in plain
            and any(word in plain for word in (*FRAME_FILTERS, *BUDGET_FLAGS))
        ):
            raise GateError(
                "%s:%d: < or > in a block with a frame-budget recipe; write an arrow"
                " or a placeholder as words, and move a command that needs a"
                " redirection to its own block" % (path, marked[0])
            )
    if unused:
        raise GateError(
            "%s: an exempt block changed or is gone; remove its entry from"
            " BLOCK_EXEMPTIONS" % path
        )


def refuse_file_options(words, budget):
    """Refuse the budget flags in ``words`` that read their value from a file
    when ``budget`` is true, and every other option that does when it is false,
    except those of PLAIN_FILE_OPTION_RE: the file can hold a filtergraph the
    gate does not see."""
    for word in words:
        is_budget = word.replace("-/", "-", 1).startswith(BUDGET_FLAGS)
        if PLAIN_FILE_OPTION_RE.fullmatch(word):
            continue
        if FILE_OPTION_RE.fullmatch(word) and is_budget == budget:
            raise GateError("%s reads a file; write the value in the recipe" % word)


def refuse_budget_forms(words):
    """Refuse budget flags in ``words`` whose value the gate cannot read: one
    from a file, one with a stream specifier, and an -extra_hw_frames that is
    repeated or not a plain decimal number."""
    refuse_file_options(words, budget=True)
    for word in words:
        if word.startswith(tuple(flag + ":" for flag in BUDGET_FLAGS)):
            raise GateError("%s: write the flag without a stream specifier" % word)
    values = [
        value
        for flag, value in zip(words, words[1:] + [""])
        if flag == "-extra_hw_frames"
    ]
    if len(values) > 1:
        raise GateError("-extra_hw_frames is repeated; give it once")
    if values and not re.fullmatch(r"[0-9]+", values[0]):
        raise GateError("cannot read -extra_hw_frames %r as a number" % values[0])


def refuse_unclear_input(words):
    """Refuse budget flags in ``words``, one ffmpeg command, that may miss the
    filtered input: ffmpeg applies them to the next -i only. "-hwaccel none"
    asks for no hardware frames, so it may precede any input."""
    inputs = [at for at, word in enumerate(words) if word == "-i"]
    every_flag = [at for at, word in enumerate(words) if word in BUDGET_FLAGS]
    flags = [at for at in every_flag if words[at : at + 2] != ["-hwaccel", "none"]]
    if flags and len(inputs) > 1:
        raise GateError(
            "cannot tell which of %d inputs the budget is for" % len(inputs)
        )
    if every_flag and inputs and every_flag[-1] > inputs[-1]:
        raise GateError(
            "%s after the last input applies to none" % words[every_flag[-1]]
        )


def budget_flags(command):
    """(extra_hw_frames or None, hardware decode), read from the shell words of
    `command` up to its first operator, as ffmpeg receives them. Flags whose
    value cannot be read are refused in the whole command."""
    operator = shell_forms(command)[1]
    try:
        words = shlex.split(command[:operator])
        refuse_budget_forms(shlex.split(command))
        refuse_budget_forms(words)
    except ValueError as exc:
        raise GateError("cannot split the command into shell words: %s" % exc) from exc
    refuse_unclear_input(words)
    extra, hw_dec = None, False
    for flag, value in zip(words, words[1:] + [""]):
        if flag == "-extra_hw_frames":
            extra = int(value)
        hw_dec = hw_dec or (flag == "-hwaccel" and value not in ("", "none"))
    return extra, hw_dec


def filter_instances(command, name):
    """Option dicts of every ``name`` or ``name@id`` instance in ``command``.

    The command is split into shell words as the shell does, then each word is
    read as FFmpeg reads a filtergraph: filters end at ``,`` or ``;``, link
    labels are dropped and whitespace around names, keys and values is trimmed
    (libavfilter/graphparser.c and av_get_token). FFmpeg-level quotes and
    backslash escapes inside a Pelorus filter are refused, as are positional
    values: the gate does not map positions to options. The name is compared
    after removing quotes and escapes, as FFmpeg reads it, so an escaped name
    is refused rather than skipped."""
    refuse_shell_forms(command, name)
    try:
        words = shlex.split(command)
    except ValueError as exc:
        raise GateError("cannot split the command into shell words: %s" % exc) from exc
    found = []
    for word in words:
        if name not in re.sub(r"[\\']", "", word):
            continue
        labels = LABEL_RE.findall(word)
        if any("'" in label or "\\" in label for label in labels):
            raise GateError("%s: quoted or escaped link labels are not read" % word)
        for part in re.split(r"[,;]", LABEL_RE.sub(" ", word)):
            plain = re.sub(r"\\(.)", r"\1", part).replace("'", "")
            head, _, value = part.partition("=")
            if plain.partition("=")[0].strip().split("@", 1)[0] != name:
                continue
            filt = part.strip()
            if plain != part:
                raise GateError(
                    "%s: quoted or escaped options are not read; write them plainly"
                    % filt
                )
            found.append(instance_options(name, value))
    # Every place the name appears once quotes, escapes and whitespace are gone
    # must be an instance read above; otherwise a form the reader does not know
    # hides a filter, and the gate refuses rather than count it as absent. The
    # count is of plain substrings: removing whitespace joins words, so a name
    # also refuses a longer word that contains it, such as a file name.
    seen = re.sub(r"[\s\\'\"]", "", command).count(name)
    if seen != len(found):
        raise GateError(
            "%s appears %d time(s) but %d instance(s) were read; write each plainly"
            % (name, seen, len(found))
        )
    return found


def instance_options(name, value):
    """Option dict of one filter instance's ``key=value:...`` string."""
    opts = {}
    for item in value.split(":"):
        if "=" in item:
            key, val = item.split("=", 1)
            if len(key.split()) != 1:
                raise GateError("%s: cannot read the option name %r" % (name, key))
            if key.strip().startswith("/"):
                raise GateError(
                    "%s: %s reads a file; write the value in the recipe"
                    % (name, key.strip())
                )
            opts[key.strip()] = val
        elif item.strip():
            raise GateError(
                "%s=%s: name each option; positional values are not read"
                % (name, value)
            )
    return opts


# FFmpeg's boolean option words (libavutil/opt.c set_string_bool), any case.
BOOL_WORDS = {
    **dict.fromkeys(("true", "y", "yes", "enable", "enabled", "on"), 1),
    **dict.fromkeys(("false", "n", "no", "disable", "disabled", "off"), 0),
}


def bool_opt(opts, key, default):
    """A boolean option as FFmpeg reads it: a word, an empty value (0) or 0 or 1.
    Refuse what FFmpeg refuses or the gate cannot read."""
    if key not in opts:
        return default
    val = opts[key].strip().lower()
    if val in BOOL_WORDS:
        return BOOL_WORDS[val]
    if val == "":
        return 0
    if re.fullmatch(r"[+-]?[0-9]+", val) and int(val) in (0, 1):
        return int(val)
    raise GateError("cannot read %s=%r as a boolean" % (key, opts[key]))


def int_opt(opts, key, default, limits=None):
    """An integer option; ``limits`` (min, max) resolves FFmpeg's names min and max
    and, like FFmpeg, refuses a number outside them. Refuse an expression the gate
    cannot evaluate rather than assume the default."""
    if key not in opts:
        return default
    val = opts[key].strip()
    names = {"default": default}
    if limits is not None:
        names.update(min=limits[0], max=limits[1])
    if val in names:
        return names[val]
    if not re.fullmatch(r"[+-]?[0-9]+", val):
        raise GateError(
            "cannot evaluate %s=%r; write a plain integer" % (key, opts[key])
        )
    if limits is not None and not limits[0] <= int(val) <= limits[1]:
        raise GateError("%s=%s is outside %d..%d" % (key, val, limits[0], limits[1]))
    return int(val)


def required_frames(command, consts):
    """Frames the Pelorus filters in ``command`` keep, or 0 when none is used."""
    need = 0
    # Every instance holds its own frames; the sum bounds the pool from above.
    for opts in filter_instances(command, "pelorus_mc_vulkan"):
        # meta=1: depth - 1 held frames plus the reference frame of the oldest one.
        # int_opt refuses a depth outside 1..max, as FFmpeg does.
        limits = (1, consts["mc_max"])
        depth = int_opt(opts, "async_depth", consts["mc_default"], limits)
        need += depth if bool_opt(opts, "meta", 1) else 1
    for opts in filter_instances(command, "pelorus_denoise_vulkan"):
        limits = (0, consts["denoise_prev_max"])
        need += int_opt(opts, "prev", consts["denoise_prev_default"], limits)
        limits = (0, consts["denoise_lookahead_max"])
        need += int_opt(opts, "lookahead", consts["denoise_lookahead_default"], limits)
    return need


def check_budget(path, recipe, lines, consts):
    """Findings of the extra-hw-frames rule for one ``recipe`` of split_blocks.
    Budget flags are read only when a filter in the command keeps frames."""
    first, command, nos = recipe
    need = required_frames(command, consts)
    refuse_file_options(shlex.split(command), budget=False)
    if not need:
        return []
    extra, hw_dec = budget_flags(command)
    if extra is None and hw_dec:
        message = (
            "hardware decode with filters that keep %d frame(s) and no -extra_hw_frames"
            % need
        )
        return [(path, first, "extra-hw-frames", message)]
    if extra is not None and extra < need:
        message = "-extra_hw_frames %s is below the %d frame(s) the filters keep" % (
            extra,
            need,
        )
        line = find_line(nos, lines, "-extra_hw_frames")
        return [(path, line, "extra-hw-frames", message)]
    return []


def check_recipes(path, text, consts, off, today=None):
    findings = []
    lines = text.splitlines()
    if "extra-hw-frames" not in off:
        refuse_redirected_blocks(path, text, today)
    for comments, commands in split_blocks(path, text):
        for first, command, nos in commands:
            encoders = ENCODER_RE.findall(command)
            kinds = {classify(e) for e in encoders}
            has_dl = re.search(r"\bhwdownload\b", command) is not None
            dl_line = find_line(nos, lines, "hwdownload")
            if has_dl and "hw" in kinds and "hw-hwdownload" not in off:
                findings.append((path, dl_line, "hw-hwdownload",
                                 "hardware encoder %s with hwdownload: full frames cross system memory"
                                 % ", ".join(e for e in encoders if classify(e) == "hw")))
            if has_dl and "sw" in kinds and "inherent" not in comments.lower() \
                    and "sw-label" not in off:
                findings.append((path, dl_line, "sw-label",
                                 "software encoder %s uses hwdownload without a '# ... inherent' comment in the block"
                                 % ", ".join(e for e in encoders if classify(e) == "sw")))
            if has_dl and "unknown" in kinds and "unknown-encoder" not in off:
                findings.append((path, dl_line, "unknown-encoder",
                                 "encoder %s is neither hardware nor software in the gate's lists"
                                 % ", ".join(e for e in encoders if classify(e) == "unknown")))
            if "extra-hw-frames" not in off:
                findings += check_budget(path, (first, command, nos), lines, consts)
    return findings


def check_table(path, text, consts, off):
    """Compare the retention table with the AVOption defaults and maxima."""
    if "retained-table" in off or TABLE_MARK not in text:
        return []
    findings = []
    lines = text.splitlines()
    start = next(i for i, x in enumerate(lines) if TABLE_MARK in x)
    expect = {
        "pelorus_mc_vulkan": (consts["mc_default"], consts["mc_max"]),
        "pelorus_denoise_vulkan": (
            consts["denoise_prev_default"] + consts["denoise_lookahead_default"],
            consts["denoise_prev_max"] + consts["denoise_lookahead_max"],
        ),
    }
    seen = set()
    for i in range(start + 1, len(lines)):
        row = lines[i].strip()
        if not row.startswith("|"):
            if seen:
                break
            continue
        cells = [c.strip() for c in row.strip("|").split("|")]
        m = re.match(r"^`(pelorus_\w+)`$", cells[0])
        if not m or m.group(1) not in expect:
            continue
        seen.add(m.group(1))
        try:
            got = (int(cells[-2]), int(cells[-1]))
        except ValueError:
            findings.append((path, i + 1, "retained-table", "last two cells of the %s row are not integers" % m.group(1)))
            continue
        if got != expect[m.group(1)]:
            findings.append((path, i + 1, "retained-table",
                             "%s keeps (default, maximum) %s in the source, the table says %s"
                             % (m.group(1), expect[m.group(1)], got)))
    for name in sorted(set(expect) - seen):
        findings.append((path, start + 1, "retained-table", "no row for %s" % name))
    return findings


def read(root, rel):
    """Return the UTF-8 text of ``root / rel``; raise GateError when it cannot be read."""
    try:
        return (root / rel).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise GateError("cannot read %s: %s" % (rel, err)) from err


def option_row(src, name, rel):
    """Return (default, max_token) of the AVOption ``name`` in ``src``."""
    m = re.search(r'\{\s*"%s",.*?\{\.i64\s*=\s*(\d+)\}\s*,\s*(\w+)\s*,\s*(\w+)\s*,' % re.escape(name),
                  src, re.S)
    if not m:
        raise GateError("cannot find the AVOption %r in %s" % (name, rel))
    return int(m.group(1)), m.group(3)


def load_constants(root):
    """Read the bounds on frame retention from the denoise and mc sources."""
    header = read(root, DENOISE_HEADER)
    denoise = read(root, DENOISE_SRC)
    mc = re.sub(r"/\*.*?\*/|//[^\n]*", "", read(root, MC_SRC), flags=re.S)
    m = re.search(r"#define\s+PEL_DENOISE_MAX_PREV\s+(\d+)", header)
    if not m:
        raise GateError("cannot find PEL_DENOISE_MAX_PREV in %s" % DENOISE_HEADER)
    max_prev = int(m.group(1))
    prev_def, prev_max = option_row(denoise, "prev", DENOISE_SRC)
    look_def, look_max = option_row(denoise, "lookahead", DENOISE_SRC)
    if prev_max != "PEL_DENOISE_MAX_PREV":
        raise GateError("the prev option maximum is %s, not PEL_DENOISE_MAX_PREV" % prev_max)
    try:
        look_max = int(look_max)
    except ValueError as err:
        raise GateError("the lookahead option maximum %r is not a number" % look_max) from err
    depth, limit = option_row(mc, "async_depth", MC_SRC)
    maximum = re.search(r"^#define\s+" + re.escape(limit) + r"\s+(\d+)\s*$", mc, re.M)
    if not maximum:
        raise GateError("cannot resolve async_depth maximum %s in %s" % (limit, MC_SRC))
    # Between submissions: depth - 1 held frames (the newest is the clone) plus the
    # reference frame of the oldest one, so depth distinct frames.
    if len(re.findall(r"^\s*AVFrame \*prev;", mc, re.M)) != 1 or re.search(r"\bring\b", mc) \
            or len(re.findall(r"\bav_frame_clone\(", mc)) != 1:
        raise GateError("%s no longer keeps exactly one cloned previous frame; update this gate" % MC_SRC)
    return {
        "mc_default": depth,
        "mc_max": int(maximum.group(1)),
        "denoise_prev_default": prev_def,
        "denoise_prev_max": max_prev,
        "denoise_lookahead_default": look_def,
        "denoise_lookahead_max": look_max,
    }


def doc_files(root):
    out = []
    readme = root / "README.md"
    if readme.is_file():
        out.append(readme)
    out.extend(sorted((root / "docs").rglob("*.md")))
    return out


def apply_exceptions(findings, today, exceptions=None):
    """Drop findings covered by an unexpired exception; flag the expired ones."""
    table = EXCEPTIONS if exceptions is None else exceptions
    out = []
    for path, line, rule, msg in findings:
        match = [e for e in table if e[0] == path and e[1] == rule]
        if match and not expired(match[0][2], today):
            continue
        if match:
            msg += " (exception expired %s: %s)" % (match[0][2].isoformat(), match[0][3])
        out.append((path, line, rule, msg))
    return out


def refuse_unscanned_entries(scanned, tables=(EXCEPTIONS, BLOCK_EXEMPTIONS)):
    """Refuse an entry for a document the gate does not scan: nothing else
    would ever report that its file was removed or renamed."""
    gone = sorted({entry[0] for table in tables for entry in table} - set(scanned))
    if gone:
        raise GateError(
            "%s: not a scanned document; remove its entry from EXCEPTIONS or"
            " BLOCK_EXEMPTIONS" % ", ".join(gone)
        )


def run(root, off, today=None):
    consts = load_constants(root)
    today = today or datetime.date.today()
    findings = []
    paths = doc_files(root)
    refuse_unscanned_entries([str(path.relative_to(root)) for path in paths])
    for path in paths:
        rel = str(path.relative_to(root))
        text = path.read_text(encoding="utf-8")
        findings += check_recipes(rel, text, consts, off, today)
        findings += check_table(rel, text, consts, off)
    return apply_exceptions(findings, today)


def report(findings):
    for path, line, rule, msg in findings:
        print("%s:%d: [%s] %s" % (path, line, rule, msg))
    print("check-doc-recipes: %d finding(s)" % len(findings))


# --- self-test --------------------------------------------------------------

FAKE_HEADER = "#define PEL_DENOISE_MAX_PREV 4\n"
FAKE_DENOISE = ('{"prev", "d", OFFSET(n_prev), AV_OPT_TYPE_INT, {.i64 = 3}, 0, PEL_DENOISE_MAX_PREV, FLAGS},\n'
                '{"lookahead", "d", OFFSET(lookahead), AV_OPT_TYPE_INT, {.i64 = 0}, 0, 1, FLAGS},\n')
FAKE_MC = (
    "#define PEL_MC_MAX_ASYNC_DEPTH 4\n"
    "    AVFrame *prev;\n    /* a 1-deep ring */\n    clone = av_frame_clone(in);\n"
    '{"async_depth", "d", OFFSET(async_depth), AV_OPT_TYPE_INT, {.i64 = 2}, 1, PEL_MC_MAX_ASYNC_DEPTH, FLAGS},\n'
)


def fence(*body):
    return "```bash\n" + "\n".join(body) + "\n```\n"


def case_table(mc, mc_max, dn_def, dn_max):
    """Build a retained-frame table with independent default and maximum values."""
    return (
        TABLE_MARK + "\n\n| Filter | Default | Maximum |\n| --- | --- | --- |\n"
        "| `pelorus_mc_vulkan` | %d | %d |\n| `pelorus_denoise_vulkan` | %d | %d |\n"
        % (mc, mc_max, dn_def, dn_max)
    )


# (name, document text, expected (line, rule) or None for a clean document)
def self_cases():
    """Pair valid recipes with planted table and frame-budget errors."""
    return (
        self_cases_encoder()
        + self_cases_retention()
        + self_cases_frames()
        + self_cases_joins()
        + self_cases_labels()
    )


def self_cases_labels():
    """Brackets in words without a Pelorus filter, such as file names, are not
    link labels and are not checked; budget flags are read from shell words."""
    return [
        (
            "a quote in brackets of a file name, no Pelorus filter",
            fence('ffmpeg -i "movie [Director\'s Cut].mkv" -c:v libx264 out.mkv'),
            None,
        ),
        (
            "-hwaccel none is software decode",
            fence("ffmpeg -hwaccel none -vf pelorus_mc_vulkan=async_depth=4 o.mkv"),
            None,
        ),
        (
            "a quoted -hwaccel is read as ffmpeg receives it",
            fence('ffmpeg "-hwaccel" vulkan -vf pelorus_mc_vulkan=async_depth=4 o.mkv'),
            (2, "extra-hw-frames"),
        ),
        (
            "a quoted -extra_hw_frames value is read as ffmpeg receives it",
            fence(
                "ffmpeg -hwaccel vulkan -extra_hw_frames '2' -vf pelorus_mc_vulkan=async_depth=4 o.mkv"
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "a quote in brackets of a file name beside a Pelorus filter",
            fence(
                'ffmpeg -extra_hw_frames 4 -i "movie [Director\'s Cut].mkv" -vf pelorus_mc_vulkan=async_depth=4 o.mkv',
            ),
            None,
        ),
    ]


def self_cases_joins():
    """Commands over several lines, joined and stripped of comments as sh does."""
    return [
        (
            "a backslash-newline joins an unquoted option string with nothing",
            fence(
                "ffmpeg -extra_hw_frames 2 -i in.mkv -vf pelorus_mc_vulkan=meta=1:\\",
                "async_depth=4 o.mkv",
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "a hash inside a quoted argument over two lines is not a comment",
            fence(
                'ffmpeg -extra_hw_frames 2 -i in.mkv -filter_complex "[0:v]null[l \\',
                '#c];[l #c]pelorus_mc_vulkan=async_depth=4[o]" -map "[o\\',
                ']" o.mkv',
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "a comment after a finished command is dropped",
            fence(
                "ffmpeg -extra_hw_frames 4 -i in.mkv -vf pelorus_mc_vulkan=async_depth=4 o.mkv # was pelorus_mc_vulkan=async_depth=1",
            ),
            None,
        ),
    ]


def self_cases_encoder():
    """Recipes that place hwdownload before hardware, software and unknown encoders."""
    nv = 'ffmpeg -i in.mkv \\\n  -vf "hwupload,pelorus_deband_vulkan,hwdownload,format=p010le" \\\n  -c:v hevc_nvenc out.mkv'
    return [
        (
            "hardware encoder with hwdownload",
            "# t\n\n" + fence(nv),
            (5, "hw-hwdownload"),
        ),
        (
            "hardware encoder, one-line quoted continuation",
            fence(
                'ffmpeg -vf "hwupload,',
                '  pelorus_deband_vulkan,hwdownload" -c:v h264_qsv o.mkv',
            ),
            (3, "hw-hwdownload"),
        ),
        (
            "hardware encoder behind an env assignment",
            fence(
                'LIBVA_DRIVER_NAME=iHD ffmpeg -vf "hwdownload" -c:v hevc_vaapi o.mkv'
            ),
            (2, "hw-hwdownload"),
        ),
        (
            "software encoder, hwdownload unlabelled",
            fence('ffmpeg -vf "hwdownload,format=yuv420p" -c:v libsvtav1 o.mkv'),
            (2, "sw-label"),
        ),
        (
            "software encoder, hwdownload labelled inherent",
            fence(
                "# hwdownload is inherent: libsvtav1 takes system-memory frames",
                'ffmpeg -vf "hwdownload,format=yuv420p" -c:v libsvtav1 o.mkv',
            ),
            None,
        ),
        (
            "hardware encoder without hwdownload",
            fence(
                'ffmpeg -vf "pelorus_deband_vulkan,hwmap=derive_device=vaapi" -c:v h264_vaapi o.mkv'
            ),
            None,
        ),
        (
            "unclassified encoder with hwdownload",
            fence('ffmpeg -vf "hwdownload" -c:v mystery_enc o.mkv'),
            (2, "unknown-encoder"),
        ),
    ]


def self_cases_retention():
    """Retained-frame tables and -extra_hw_frames budgets against the source bounds."""
    return [
        (
            "retained table disagrees with the source (mc)",
            case_table(1, 4, 3, 5),
            (5, "retained-table"),
        ),
        (
            "retained table disagrees with the source (denoise maximum)",
            case_table(2, 4, 3, 4),
            (6, "retained-table"),
        ),
        ("retained table matches the source", case_table(2, 4, 3, 5), None),
        ("stale mc maximum", case_table(2, 3, 3, 5), (5, "retained-table")),
        (
            "mc depth named max exceeds pool",
            fence(
                'ffmpeg -extra_hw_frames 2 -i in.mkv -vf "pelorus_mc_vulkan=async_depth=max" o.mkv'
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "denoise prev and lookahead named max exceed pool",
            fence(
                'ffmpeg -extra_hw_frames 4 -i in.mkv -vf "pelorus_denoise_vulkan=prev=max:lookahead=max" o.mkv'
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "mc empty meta reads as off",
            fence(
                'ffmpeg -extra_hw_frames 1 -i in.mkv -vf "pelorus_mc_vulkan=meta=:async_depth=4" o.mkv'
            ),
            None,
        ),
        (
            "mc meta=false ignores depth",
            fence(
                'ffmpeg -extra_hw_frames 1 -i in.mkv -vf "pelorus_mc_vulkan=meta=false:async_depth=4" o.mkv'
            ),
            None,
        ),
        (
            "mc default exceeds one frame",
            fence('ffmpeg -extra_hw_frames 1 -i in.mkv -vf "pelorus_mc_vulkan" o.mkv'),
            (2, "extra-hw-frames"),
        ),
    ]


def self_cases_frames():
    """-extra_hw_frames budgets for mc and denoise recipes."""
    return [
        (
            "mc explicit depth exceeds pool",
            fence(
                'ffmpeg -extra_hw_frames 3 -i in.mkv -vf "pelorus_mc_vulkan=async_depth=4" o.mkv'
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "mc without readback ignores depth",
            fence(
                'ffmpeg -extra_hw_frames 1 -i in.mkv -vf "pelorus_mc_vulkan=meta=0:async_depth=4" o.mkv'
            ),
            None,
        ),
        (
            "mc synchronous readback",
            fence(
                'ffmpeg -extra_hw_frames 1 -i in.mkv -vf "pelorus_mc_vulkan=async_depth=1" o.mkv'
            ),
            None,
        ),
        (
            "hardware decode, mc, no -extra_hw_frames",
            fence(
                'ffmpeg -hwaccel cuda -i in.mkv -vf "pelorus_mc_vulkan" -c:v hevc_nvenc o.mkv'
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "-extra_hw_frames below denoise prev + lookahead",
            fence(
                "ffmpeg -hwaccel vaapi -extra_hw_frames 3 -i in.mkv "
                '-vf "pelorus_denoise_vulkan=prev=4:lookahead=1" -c:v hevc_vaapi o.mkv'
            ),
            (2, "extra-hw-frames"),
        ),
        (
            "-extra_hw_frames covers mc + denoise",
            fence(
                "ffmpeg -hwaccel vaapi -extra_hw_frames 5 -i in.mkv "
                '-vf "pelorus_mc_vulkan,pelorus_denoise_vulkan=prev=3" -c:v hevc_vaapi o.mkv'
            ),
            None,
        ),
    ]


def self_test():
    """Exercise all recipe diagnostics with each matching rule enabled and disabled."""
    failures = 0
    consts = {
        "mc_default": 2,
        "mc_max": 4,
        "denoise_prev_default": 3,
        "denoise_prev_max": 4,
        "denoise_lookahead_default": 0,
        "denoise_lookahead_max": 1,
    }
    for name, text, expect in self_cases():
        try:
            got = check_recipes("t.md", text, consts, ()) + check_table(
                "t.md", text, consts, ()
            )
        except GateError as exc:
            failures += 1
            print("self-test FAIL: %s: refused: %s" % (name, exc))
            continue
        pairs = [(line, rule) for _, line, rule, _ in got]
        if expect is None:
            ok = not got
        else:
            ok = pairs == [expect]
        if not ok:
            failures += 1
            print("self-test FAIL: %s: expected %s, got %s" % (name, expect, pairs))
            continue
        if expect is not None:
            # Proven check: with the rule switched off the same defect passes.
            off = (expect[1],)
            quiet = check_recipes("t.md", text, consts, off) + check_table(
                "t.md", text, consts, off
            )
            if quiet:
                failures += 1
                print(
                    "self-test FAIL: %s: still reported with %s disabled"
                    % (name, expect[1])
                )
    failures += self_test_exceptions()
    failures += self_test_constants()
    failures += self_test_unreadable_options()
    failures += self_test_strip_comment()
    failures += self_test_fences()
    failures += self_test_unclear_fences()
    failures += self_test_entry_tables()
    failures += self_test_block_exemptions()
    if failures:
        print("check-doc-recipes self-test: %d failure(s)" % failures)
        return 1
    print("check-doc-recipes self-test: ok")
    return 0


def self_test_exceptions():
    failures = 0
    finding = [("a.md", 3, "hw-hwdownload", "m"), ("b.md", 4, "hw-hwdownload", "m"),
               ("a.md", 5, "sw-label", "m")]
    table = (("a.md", "hw-hwdownload", datetime.date(2027, 1, 1), "reason"),)
    live = apply_exceptions(finding, datetime.date(2026, 10, 10), table)
    if [(f[0], f[2]) for f in live] != [("b.md", "hw-hwdownload"), ("a.md", "sw-label")]:
        failures += 1
        print("self-test FAIL: an exception must cover one file and one rule only: %s" % live)
    if apply_exceptions(finding, table[0][2], table) != live:
        failures += 1
        print("self-test FAIL: an exception must hold on its expiry date")
    dead = apply_exceptions(finding, datetime.date(2027, 1, 2), table)
    if len(dead) != 3 or "expired" not in dead[0][3]:
        failures += 1
        print("self-test FAIL: an expired exception still suppresses: %s" % dead)
    if any(expired(e[2], datetime.date.today()) for e in EXCEPTIONS):
        failures += 1
        print("self-test FAIL: a declared exception has expired; renew or remove it")
    return failures


def self_test_constants():
    """Require each source of the documented retention bounds."""
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rel, body in ((DENOISE_HEADER, FAKE_HEADER), (DENOISE_SRC, FAKE_DENOISE), (MC_SRC, FAKE_MC)):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(body, encoding="utf-8")
        try:
            got = load_constants(root)
        except GateError as exc:
            print("self-test FAIL: constants from a well-formed tree: %s" % exc)
            return 1
        if got != {
            "mc_default": 2,
            "mc_max": 4,
            "denoise_prev_default": 3,
            "denoise_prev_max": 4,
            "denoise_lookahead_default": 0,
            "denoise_lookahead_max": 1,
        }:
            failures += 1
            print("self-test FAIL: constants parsed as %s" % got)
        try:
            run(root, ())
            got = ""
        except GateError as exc:
            got = str(exc)
        # The tree holds none of the documents the declared entries name.
        for entry in EXCEPTIONS + BLOCK_EXEMPTIONS:
            if entry[0] not in got:
                failures += 1
                print("self-test FAIL: missing %s was not refused" % entry[0])
        failures += self_test_broken_sources(root)
    return failures + self_test_disable_arg()


def self_test_broken_sources(root):
    """Refuse each malformed or missing source of the retention bounds."""
    failures = 0
    for label, rel, body in (
        (
            "a missing depth option",
            MC_SRC,
            FAKE_MC.replace('"async_depth"', '"other"'),
        ),
        ("an undefined depth maximum", MC_SRC, FAKE_MC.split("\n", 1)[1]),
        ("a ring added to mc", MC_SRC, FAKE_MC + "AVFrame *ring[2];\n"),
        (
            "a missing lookahead option",
            DENOISE_SRC,
            FAKE_DENOISE.splitlines()[0] + "\n",
        ),
        ("a missing header constant", DENOISE_HEADER, "\n"),
    ):
        saved = (root / rel).read_text(encoding="utf-8")
        (root / rel).write_text(body, encoding="utf-8")
        try:
            load_constants(root)
            failures += 1
            print("self-test FAIL: %s was not refused" % label)
        except GateError:
            # Expected: invalid recipe constants must be refused.
            pass
        (root / rel).write_text(saved, encoding="utf-8")
    (root / MC_SRC).unlink()
    try:
        load_constants(root)
        failures += 1
        print("self-test FAIL: a missing source was not refused")
    except GateError:
        # Expected: missing source file must raise GateError.
        pass
    return failures


SELF_CONSTS = {
    "mc_default": 2,
    "mc_max": 4,
    "denoise_prev_default": 3,
    "denoise_prev_max": 4,
    "denoise_lookahead_default": 0,
    "denoise_lookahead_max": 1,
}


def self_test_unreadable_options():
    """An option value the gate cannot evaluate is refused, never read as the default."""
    consts = SELF_CONSTS
    failures = 0
    for value in (
        "pelorus_mc_vulkan=async_depth=2*2",
        "pelorus_mc_vulkan=meta=maybe",
        "pelorus_mc_vulkan=async_depth=1:meta=auto2",
        "pelorus_mc_vulkan=meta=2",
        "pelorus_mc_vulkan=async_depth=0",
        "pelorus_mc_vulkan=async_depth=5",
        "pelorus_denoise_vulkan=prev=-1",
        "pelorus_denoise_vulkan=prev=5",
        "pelorus_denoise_vulkan=lookahead=2",
        "pelorus_denoise_vulkan=lookahead=-1",
        "pelorus_denoise_vulkan=prev=\u0663",
        "pelorus_mc_vulkan=16:24:1:4",
        "pelorus_denoise_vulkan@d=4:1",
        "pelorus_mc_vulkan='async_depth=4'",
        "pelorus_mc_vulkan=async_depth=4\\,",
        "pelorus_mc_vulkan=async\\_depth=4",
        "pelorus_mc_\\\\vulkan=async_depth=4",
        "'pelorus_mc_vulkan'=async_depth=4",
        "null['a,b'];['a,b']pelorus_mc_vulkan=async_depth=4",
        "null[a\\\\b];[a\\\\b]pelorus_mc_vulkan=async_depth=4",
        # Only the hidden-name count refuses these two: a line continuation
        # inside the name, and an escaped bracket that swallows the filter.
        "pelorus_mc_vul kan=async_depth=4",
        "metadata=key=a\\\\[b,pelorus_mc_vulkan=async_depth=4[out]",
        "pelorus_mc_vulkan=async_ depth=4",
        # FFmpeg reads the value of a /option from a file.
        "pelorus_mc_vulkan=/async_depth=depth.txt",
        "pelorus_mc_vulkan@m=async_depth=1:/meta=meta.txt",
        "pelorus_mc_vulkan= /bsize=bsize.txt",
        "pelorus_denoise_vulkan=/prev=prev.txt",
        "pelorus_denoise_vulkan=prev=1:/lookahead=look.txt",
        "pelorus_mc_vulkan=async_depth=4\" '",
    ):
        try:
            required_frames('-vf "%s"' % value, consts)
            failures += 1
            print("self-test FAIL: %s was not refused" % value)
        except GateError:
            # Expected: an unreadable option value must stop the gate.
            pass
    return (
        failures
        + self_test_option_bounds()
        + self_test_shell_forms()
        + self_test_budget_forms()
    )


def self_test_strip_comment():
    """A shell comment starts at an unquoted, unescaped # that begins a word."""
    failures = 0
    for line, want in (
        ("ffmpeg -i a o.mkv # note", "ffmpeg -i a o.mkv "),
        ("ffmpeg -vf metadata=key=a\\ #x,null o.mkv", None),
        ("ffmpeg -vf 'drawtext=text=#1' o.mkv", None),
        ("ffmpeg -vf 'drawtext=text= #1' o.mkv", None),
        ('ffmpeg -vf "drawtext=text= #1" o.mkv', None),
        ("ffmpeg -vf drawtext=text=a#1 o.mkv", None),
    ):
        got = strip_comment(line)
        if got != (line if want is None else want):
            failures += 1
            print("self-test FAIL: strip_comment(%r) = %r" % (line, got))
    return failures


def self_test_option_bounds():
    """Each end of an option range is accepted and counted."""
    consts, failures = SELF_CONSTS, 0
    for value, want in (
        ('"pelorus_mc_vulkan=async_depth=1"', 1),
        ('"pelorus_mc_vulkan=async_depth=4"', 4),
        ('"pelorus_denoise_vulkan=prev=0:lookahead=0"', 0),
        ('"pelorus_denoise_vulkan=prev=4:lookahead=1"', 5),
        ('"pelorus_mc_vulkan@a=async_depth=4"', 4),
        ('"pelorus_denoise_vulkan@d=prev=4:lookahead=1"', 5),
        ("'pelorus_mc_vulkan=async_depth=4'", 4),
        ("'pelorus_mc_vulkan=meta=0:async_depth=4'", 1),
        ("pelorus_mc_vulkan='async_depth=4'", 4),
        ('"pelorus_mc_vulkan=meta=1: async_depth=4"', 4),
        ('"pelorus_denoise_vulkan = prev=4 : lookahead=1"', 5),
        ('"xpelorus_mc_vulkan=async_depth=4"', "refused"),
        ('"[a] pelorus_mc_vulkan@m=async_depth=3 [o];[o]null"', 3),
        ('"pelorus_mc_vulkan@a-b.c=async_depth=4"', 4),
        ('"pelorus_mc_vulkan@a=async_depth=1,pelorus_mc_vulkan@b=async_depth=4"', 5),
        ('"pelorus_mc_vulkan_x=async_depth=4"', "refused"),
        ('"pelorus_denoise_vulkan=prev=1,pelorus_denoise_vulkan=prev=2"', 3),
        ('"null[a,b];[a,b]pelorus_mc_vulkan=async_depth=4[v]"', 4),
        ('"null[a;b];[a;b]pelorus_mc_vulkan=async_depth=4[v]"', 4),
        ('"pelorus_mc_vulkan=async_depth=3,pelorus_denoise_vulkan=prev=1"', 4),
    ):
        try:
            got = required_frames("-vf %s" % value, consts)
        except GateError:
            got = "refused"
        if got != want:
            failures += 1
            print("self-test FAIL: %s: want %s frame(s), got %s" % (value, want, got))
    return failures


def shell_form_cases():
    """(command, frames wanted or "refused"): every form other than plain shell
    words is refused, one case per refused character; operators and
    redirections are read as bash reads them."""
    mc = "pelorus_mc_vulkan=async_depth=4"
    return (
        ("ffmpeg -vf $'pelorus_mc_vul\\x6ban=async_depth=4' o.mkv", "refused"),
        ('ffmpeg -vf $"null" -vf "%s" o.mkv' % mc, "refused"),
        ("ffmpeg $HW -vf %s o.mkv" % mc, "refused"),
        ('ffmpeg -vf "hwupload,$f,hwdownload" -f null -', "refused"),
        ("ffmpeg -vf `cat graph.txt` o.mkv", "refused"),
        ('ffmpeg -vf "`cat graph.txt`" o.mkv', "refused"),
        ("ffmpeg -vf pelorus_mc_vul{kan=async_depth=4,x} o.mkv", "refused"),
        ("ffmpeg -vf [in]%s o.mkv" % mc, "refused"),
        ('ffmpeg -vf "%s" o*.mkv' % mc, "refused"),
        ('ffmpeg -vf "%s" o?.mkv' % mc, "refused"),
        ('ffmpeg -vf "%s" ~/o.mkv' % mc, "refused"),
        ('ffmpeg -vf "%s" o.mkv > >(cat)' % mc, "refused"),
        ('ffmpeg -vf "%s" o.mkv !x' % mc, "refused"),
        ('ffmpeg -vf "%s,!x" o.mkv' % mc, "refused"),
        ("ffmpeg -vf '%s' o.mkv '$HOME' '!x' '{a,b}'" % mc, 4),
        ('ffmpeg -vf "%s" -f null - 2>&1 | grep frame' % mc, "refused"),
        ('ffmpeg -vf "%s" -f null - | grep frame 2>&1' % mc, 4),
        ('ffmpeg -vf "%s" a"<b>".mkv' % mc, 4),
        ("ffmpeg -i a.mkv -f null - 2>&1 | grep frame", 0),
        ("ffmpeg -vf %s o.mkv >x | grep y >z" % mc, "refused"),
        ("ffmpeg -vf %s o.mkv &>x" % mc, "refused"),
        ('ffmpeg -hw"accel" vulkan -i a o.mkv 2>x', "refused"),
        ("ffmpeg -extra_hw_frames 1 -i a o.mkv 2>x", "refused"),
        ('ffmpeg -vf "%s;x" o.mkv' % mc, 4),
        ('ffmpeg -vf "%s" a.mkv; ffmpeg -extra_hw_frames 9 b.mkv' % mc, "refused"),
        ('ffmpeg -vf "%s" a; ffmpeg -hwaccel vulkan b | cat' % mc, "refused"),
        ('ffmpeg -i a.mkv o.mkv && ffmpeg -vf "%s" o.mkv' % mc, "refused"),
        ("ffmpeg -vf %s o.mkv | ffmpeg -hwaccel vulkan -i - o.mkv" % mc, "refused"),
        ("ffmpeg -i a.mkv o.mkv | ffmpeg -hwaccel vulkan -i - o.mkv", 0),
    )


def self_test_shell_forms():
    """Each shell form shlex reads otherwise than bash is refused where it
    matters, and read as bash does where it does not."""
    failures = 0
    for command, want in shell_form_cases():
        try:
            got = required_frames(command, SELF_CONSTS)
        except GateError:
            got = "refused"
        if got != want:
            failures += 1
            print("self-test FAIL: %s: want %s, got %s" % (command, want, got))
    return failures


def budget_form_cases():
    """(command, budget_flags result or "refused"): forms whose value or filter
    the gate cannot read are refused; the plain spellings are still read."""
    mc = "-vf pelorus_mc_vulkan=async_depth=4 o.mkv"
    return (
        ("ffmpeg -extra_hw_frames 1+1 %s" % mc, "refused"),
        ("ffmpeg -extra_hw_frames 0x1 %s" % mc, "refused"),
        ("ffmpeg -extra_hw_frames -1 %s" % mc, "refused"),
        ("ffmpeg -extra_hw_frames 2>&1 1 %s" % mc, "refused"),
        ("ffmpeg %s -extra_hw_frames" % mc, "refused"),
        ("ffmpeg %s -extra_hw_frames| cat" % mc, "refused"),
        ("ffmpeg -extra_hw_frames 9 -extra_hw_frames 0 %s" % mc, "refused"),
        ("ffmpeg -extra_hw_frames 9 -extra_hw_frames:v 0 %s" % mc, "refused"),
        ("ffmpeg -hwaccel:v vulkan %s" % mc, "refused"),
        ("ffmpeg -/hwaccel h.txt %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -extra_hw_frames 4 %s" % mc, (4, True)),
        ("ffmpeg -hwaccel none %s" % mc, (None, False)),
        ("ffmpeg -hwaccel none -i a -i b %s" % mc, (None, False)),
        ("ffmpeg -hwaccel none -i a -hwaccel vulkan -i b %s" % mc, "refused"),
        ("ffmpeg -hwaccel none -i a -hwaccel none -i b %s" % mc, (None, False)),
        ("ffmpeg -i a -hwaccel none %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -i a -hwaccel none %s" % mc, "refused"),
        ("ffmpeg -hwaccel none -i a -i b -hwaccel none %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -extra_hw_frames 4 -i a %s" % mc, (4, True)),
        ("ffmpeg -hwaccel vulkan -i a -extra_hw_frames 4 %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -i a -extra_hw_frames 4 -i b %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -extra_hw_frames 4 -i a -i b %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -i a -i b %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -i a %s | grep -i x" % mc, (None, True)),
        ("ffmpeg -hwaccel vulkan -i a -i b %s | grep -i x" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -i a %s \\>| grep -i x" % mc, (None, True)),
        ("ffmpeg -hwaccel vulkan -i a %s '>'| grep -i x" % mc, (None, True)),
        ("ffmpeg -hwaccel vulkan -i a %s && x -i b" % mc, (None, True)),
        ("ffmpeg -i a %s | x -hwaccel:v vulkan" % mc, "refused"),
        ("ffmpeg -i a -hwaccel vulkan %s" % mc, "refused"),
        ("ffmpeg -i a -i b %s" % mc, (None, False)),
        (
            "ffmpeg -hwaccel vaapi -hwaccel_output_format vaapi -i /a/b_script %s" % mc,
            (None, True),
        ),
    )


def self_test_budget_forms():
    """Each budget or filter form the gate cannot read is refused."""
    failures = 0
    for command, want in budget_form_cases():
        try:
            got = budget_flags(command)
        except GateError:
            got = "refused"
        if got != want:
            failures += 1
            print("self-test FAIL: %s: want %s, got %s" % (command, want, got))
    return failures + self_test_budget_scope() + self_test_redirection_message()


def command_start_cases():
    """(command, rules found or "refused") for the forms bash allows before and
    around the command name, for harmless blocks the rule refuses too, and
    for blocks outside it."""
    mc = "-vf pelorus_mc_vulkan=async_depth=4 o.mkv"
    hw = "-hwaccel vulkan -i a %s" % mc
    denoise = "-vf pelorus_denoise_vulkan o.mkv"
    found = ["extra-hw-frames"]
    hidden = (
        *("ffmpeg>x", "ffmpeg<x", "ffmpeg&>x", "ffmpeg&>>x", "ffmpeg 2>x", ">x ffmpeg"),
        *("<x ffmpeg", "A=1 2> x &>y ffmpeg", "A=1 ffmpeg>x", ">a>b ffmpeg"),
        *("2>&1>x ffmpeg", "{fd}>x ffmpeg", '>"a b" ffmpeg', "2>&-ffmpeg"),
        *("<&- ffmpeg", "cat <x | ffmpeg", ">x ./ffmpeg", '>x "ffmpeg"', ">x f\\fmpeg"),
        *(
            "A=1 ffmpeg\\\n>x",
            "A=1 ffm\\\npeg>x",
            ">\\\nx ffmpeg",
            ">x \\\n/bin/ffmpeg",
        ),
        *('>"a\nb" ffmpeg', '>x A="1\n2" ffmpeg', "# c\n>x ffmpeg", "make\n>x ffmpeg"),
    )
    return tuple(("%s %s" % (start, hw), "refused") for start in hidden) + (
        (">x ffmpeg -i a %s" % mc, "refused"),
        (">x ffmpeg -i a %s" % denoise, "refused"),
        ('>x ffmpeg -i a -vf pelorus_"mc"_vulkan o.mkv', "refused"),
        (">x ffmpeg -i a -vf pelorus_'mc'_vulkan o.mkv", "refused"),
        (">x ffmpeg -hwaccel vulkan -i a -/vf f.txt o.mkv", "refused"),
        (">x ffmpeg -extra_hw_frames 1 -i a -/vf f.txt o.mkv", "refused"),
        ("ffmpeg -i a o.mkv\n>x ffmpeg %s" % hw, "refused"),
        (">x ffmpeg %s\nffmpeg -i a o.mkv" % hw, "refused"),
        ("make\n```\n```\n>x ffmpeg %s" % hw, "refused"),
        (">x ffmpeg -i a o.mkv", []),
        (">x other %s" % hw, []),
        ("sudo ffmpeg %s" % hw, []),
        ("make >x\nffmpeg %s" % hw, "refused"),
        ("A=$b >x \\\n ffmpeg %s" % hw, "refused"),
        ("# decode -> encode\nffmpeg %s" % hw, "refused"),
        ("ffmpeg %s\n# decode -> encode" % hw, "refused"),
        ("# decode -> encode\nffmpeg -i a o.mkv", []),
        ("make ffmpeg >x\n```\n```\nffmpeg %s" % hw, found),
        ("A=1 ffmpeg %s" % hw, found),
    )


def quoted_newline_cases():
    """(command, "refused") for a line that starts with ffmpeg inside a quote:
    the gate reads it as a command, bash as text."""
    hw = "-hwaccel vulkan -extra_hw_frames 0 -i a -vf null,%s,null o.mkv"
    mc = hw % "pelorus_mc_vulkan=async_depth=4"
    denoise = "-hwaccel vulkan -i a -vf null,pelorus_denoise_vulkan,null o.mkv"
    starts = (
        *('>"x\nffmpeg " ffmpeg', 'ffmpeg>"x\nffmpeg "', '<<<"\nffmpeg " ffmpeg'),
        *('&>>"x\nffmpeg " ffmpeg', '>x A="\nffmpeg " ffmpeg'),
        'A="\nffmpeg " >x ffmpeg',
    )
    return (
        *(('%s %s #"' % (start, mc), "refused") for start in starts),
        ('>"x\nffmpeg " ffmpeg %s #"' % denoise, "refused"),
        (">'x\nffmpeg ' ffmpeg %s #'" % mc, "refused"),
    )


def self_test_redirection_message():
    """The refusal names the first line with < or > and how to reword it."""
    text = "a > b\n\n" + fence("# a", "# b -> c", "ffmpeg -hwaccel x -i a b", "# >")
    try:
        check_recipes("t.md", text, SELF_CONSTS, ())
    except GateError as exc:
        message = str(exc)
        if message.startswith("t.md:5: ") and "own block" in message:
            return 0
        print("self-test FAIL: redirection message: %s" % message)
        return 1
    print("self-test FAIL: an arrow next to a budget flag was not refused")
    return 1


def fence_cases():
    """(name, Markdown lines before an ordinary recipe that breaks the
    frame-budget rule, lines on which a finding is expected besides it)."""
    bad = "ffmpeg -hwaccel vulkan -i a -vf pelorus_mc_vulkan o.mkv"
    tick, tilde = "`" * 3, "~" * 3
    return (
        ("tilde fence", (tilde + "bash", bad, tilde), [2]),
        ("tilde fence, longer closer", (tilde, bad, tilde + "~  "), [2]),
        ("backticks in a tilde fence", (tilde, tick, bad, tilde), [3]),
        ("tildes in a backtick fence", (tick, tilde, bad, tick), [3]),
        ("tilde fence, backtick in its text", (tilde + "a`b", bad, tilde), [2]),
        (
            "three backticks in a fence of four",
            ("`" + tick, tick, bad, "`" + tick),
            [3],
        ),
        (
            "recipe before the inner line",
            ("`" + tick, bad, tick, bad, "`" + tick),
            [2, 4],
        ),
        (
            "three tildes in a fence of four",
            ("~" + tilde, tilde, bad, "~" + tilde),
            [3],
        ),
        ("no closer with text after it", (tick, tick + "x", bad, tick), [3]),
        (
            "list fence",
            ("- a", "", "    " + tick + "bash", "    " + bad, "    " + tick),
            [4],
        ),
        ("closer left of a one-column opener", (" " + tick, bad, tick), [2]),
        (
            "no closer three columns deeper than one",
            (" " + tick, "    " + tick, bad, tick),
            [3],
        ),
        (
            "closer in any list",
            ("- a", "    " + tick, "    " + bad, "     " + tick),
            [3],
        ),
        ("closer one column deeper", ("  " + tick, "  " + bad, "   " + tick), [2]),
        (
            "no closer seven columns in",
            ("   " + tick, " " * 7 + tick, "   " + bad, "   " + tick),
            [3],
        ),
        ("closer three columns deeper", (tick, bad, "   " + tick), [2]),
        ("no closer four columns deeper", (tick, "    " + tick, bad, tick), [3]),
        ("no closer behind a tab", (tick, "\t" + tick, bad, tick), [3]),
        ("inline code is no fence", (tick + "x" + tick, bad), []),
    )


def unclear_fence_cases():
    """(name, opener indentation, second line): whether that line ends the fence
    depends on the list item around it."""
    tick = "`" * 3
    return (
        ("closer four columns in", 3, "    " + tick),
        ("closer three columns deeper", 4, " " * 7 + tick),
        ("closer left of the opener", 4, " " + tick),
        ("closer left of every list", 6, tick),
        ("text left of a list item", 2, "x"),
        ("text one column left", 4, "   x"),
    )


def self_test_unclear_fences():
    """A line that ends a fence only in some lists stops the gate, with the
    budget rule on or off, and the message names it."""
    failures = 0
    for name, opener, line in unclear_fence_cases():
        text = "\n".join((" " * opener + "```", "", line, " " * opener + "```"))
        for off in ((), ("extra-hw-frames",)):
            try:
                check_recipes("t.md", text, SELF_CONSTS, off)
                got = "accepted"
            except GateError as exc:
                got = str(exc)
            if not got.startswith("t.md:3: ") or "line 1;" not in got:
                failures += 1
                print("self-test FAIL: %s, %s off: got %r" % (name, off, got))
    return failures


def self_test_entry_tables():
    """An entry holds through its expiry date, and its document must be scanned."""
    failures = 0
    day = datetime.date(2027, 1, 1)
    for today, want in ((day, False), (datetime.date(2027, 1, 2), True)):
        if expired(day, today) != want:
            failures += 1
            print("self-test FAIL: entry until %s read on %s" % (day, today))
    tables = ((("a.md", "rule", day, "r"),), (("b.md", "digest", day, "r"),))
    for scanned, want in (
        (("a.md", "b.md"), ""),
        (("a.md",), "b.md:"),
        (("b.md",), "a.md:"),
    ):
        try:
            refuse_unscanned_entries(scanned, tables)
            got = ""
        except GateError as exc:
            got = str(exc)
        if not got.startswith(want) or bool(got) != bool(want):
            failures += 1
            print("self-test FAIL: scanned %s: got %r" % (scanned, got))
    return failures


def self_test_fences():
    """Each form of fence is read to its own closer and no further. The prose
    recipe between the fences must not be read, the one in the last fence must."""
    bad = "ffmpeg -hwaccel vulkan -i a -vf pelorus_mc_vulkan o.mkv"
    failures = 0
    for name, before, want in fence_cases():
        text = "\n".join((*before, bad, fence(bad)))
        try:
            found = check_recipes("t.md", text, SELF_CONSTS, ())
            got = [line for _, line, _, _ in found]
        except GateError as exc:
            got = str(exc)
        if got != [*want, len(before) + 3]:
            failures += 1
            print("self-test FAIL: %s: findings on lines %s" % (name, got))
    return failures


def exemption_outcome(body, path, today, table):
    """The gate's error for one code block, or "" when it is accepted."""
    try:
        refuse_redirected_blocks(path, fence(*body), today, table)
    except GateError as exc:
        return str(exc)
    return ""


def self_test_block_exemptions():
    """An exemption covers one text in one file until its expiry, and no more."""
    body = ("# a -> b", "ffmpeg -hwaccel x -i a b")
    digest = hashlib.sha256("\n".join(body).encode()).hexdigest()
    day, late = datetime.date(2027, 1, 1), datetime.date(2027, 1, 2)
    table = (("a.md", digest, day, "reason"),)
    cases = (
        ("exempt block", body, "a.md", day, ""),
        ("other file", body, "b.md", day, "< or >"),
        ("one character changed", (body[0], body[1] + "c"), "a.md", day, "< or >"),
        (
            "changed to a harmless block",
            ("# a", body[1]),
            "a.md",
            day,
            "changed or is gone",
        ),
        ("expired", body, "a.md", late, "expired 2027-01-01"),
    )
    failures = 0
    for name, block, path, today, want in cases:
        got = exemption_outcome(block, path, today, table)
        if want not in got or bool(want) != bool(got):
            failures += 1
            print("self-test FAIL: %s: got %r" % (name, got))
    if any(expired(entry[2], datetime.date.today()) for entry in BLOCK_EXEMPTIONS):
        failures += 1
        print("self-test FAIL: a block exemption has expired; renew or remove it")
    return failures


def redirection_cases():
    """(command, rules found or "refused"): a redirection anywhere in the block
    stops the scan next to a frame-keeping filter or a budget flag."""
    mc = "-vf pelorus_mc_vulkan=async_depth=4 o.mkv"
    hw = "ffmpeg -hwaccel vulkan -extra_hw_frames 4"
    return (
        ("%s -extra_hw_frames>x 0 -i a %s" % (hw, mc), "refused"),
        ("%s -i a %s >x | grep y >z" % (hw, mc), "refused"),
        ("ffmpeg -extra_hw_frames 4 -i a o.mkv 2>x", "refused"),
        ("ffmpeg -filter_complex_script>x g.txt -i a o.mkv", "refused"),
        ("ffmpeg -filter_complex_script<x g.txt -i a o.mkv", "refused"),
        ("ffmpeg -filter_complex_script&>x g.txt -i a o.mkv", "refused"),
        ("%s -i>x a -i b %s" % (hw, mc), "refused"),
        ("%s -i<x a -i b %s" % (hw, mc), "refused"),
        ("%s -i a %s > x" % (hw, mc), "refused"),
        ("%s 2>x -i a %s" % (hw, mc), "refused"),
        ("%s -i a %s <&3" % (hw, mc), "refused"),
        ("%s -i a %s &>x" % (hw, mc), "refused"),
        ("%s -i a %s >|x" % (hw, mc), "refused"),
        ("%s -i a %s 2>&1 | grep x" % (hw, mc), "refused"),
        ("%s -i a %s | grep x >y" % (hw, mc), "refused"),
        ("ffmpeg -i a %s >x" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan -i a o.mkv 2>x", "refused"),
        ('ffmpeg -hw"accel" vulkan -i a o.mkv 2>x', "refused"),
        ("ffmpeg -i a.mkv o.mkv 2>x <y", []),
        ("%s -i a %s | grep x | cat" % (hw, mc), []),
    )


def budget_scope_cases():
    """(command, rules found or "refused") with the extra-hw-frames rule on. A
    budget flag the gate cannot read stops it only next to a filter that keeps
    frames; a graph in a file or an expansion can hide such a filter, so they
    always do, and a file that holds metadata never does."""
    mc = "-vf pelorus_mc_vulkan=async_depth=4 o.mkv"
    return (
        ("ffmpeg -hwaccel:v vulkan -i a.mkv o.mkv", []),
        ("ffmpeg -extra_hw_frames:v 2 -i a.mkv o.mkv", []),
        ("ffmpeg -extra_hw_frames 1+1 -i a.mkv o.mkv", []),
        ("ffmpeg -extra_hw_frames 1 -i a -extra_hw_frames 2 -i b o.mkv", []),
        ("ffmpeg -/hwaccel h.txt -i a.mkv o.mkv", []),
        ("ffmpeg -hwaccel vulkan -i a -i b -vf scale=2:2 o.mkv", []),
        ("ffmpeg -hwaccel vulkan -i a -extra_hw_frames 4 -i b %s" % mc, "refused"),
        ("ffmpeg -i a.mkv -/metadata title.txt o.mkv", []),
        ("ffmpeg -i a.mkv -/metadata:s:v:0 title.txt o.mkv", []),
        ("ffmpeg -extra_hw_frames 4 -/metadata title.txt %s" % mc, []),
        ("ffmpeg -i a.mkv -/metadata_x f.txt o.mkv", "refused"),
        ('ffmpeg -i a.mkv "$opts" o.mkv', "refused"),
        ("ffmpeg -hwaccel:v vulkan %s" % mc, "refused"),
        ("ffmpeg -/hwaccel h.txt %s" % mc, "refused"),
        ("ffmpeg -hwaccel vulkan %s" % mc, ["extra-hw-frames"]),
        ("ffmpeg -hwaccel vulkan -/vf f.txt o.mkv", "refused"),
        ("ffmpeg -hwaccel vulkan -/filter_complex f.txt o.mkv", "refused"),
        ("ffmpeg -hwaccel vulkan -filter_complex_script f.txt o.mkv", "refused"),
        ("ffmpeg -hwaccel vulkan -filter_script:v f.txt o.mkv", "refused"),
        ("ffmpeg -i a.mkv o.mkv; ffmpeg -/vf f.txt o.mkv", "refused"),
    )


def self_test_budget_scope():
    """The budget refusals stop the scan only where the rule applies: next to a
    frame-keeping or hidden filter, and never when the rule is disabled."""
    failures = 0
    cases = (
        *command_start_cases(),
        *quoted_newline_cases(),
        *redirection_cases(),
        *budget_scope_cases(),
    )
    for command, want in cases:
        for off, expected in (((), want), (("extra-hw-frames",), [])):
            try:
                found = check_recipes("t.md", fence(command), SELF_CONSTS, off)
                got = [rule for _, _, rule, _ in found]
            except GateError:
                got = "refused"
            if got != expected:
                failures += 1
                print(
                    "self-test FAIL: %s with %s off: want %s, got %s"
                    % (command, off, expected, got)
                )
    return failures


def self_test_disable_arg():
    """A --disable without its value must exit 2."""
    try:
        parse_args(["--disable"])
    except SystemExit as exc:
        if exc.code != 2:
            print(
                "self-test FAIL: missing --disable value: want exit 2, got %d"
                % exc.code
            )
            return 1
        return 0
    print("self-test FAIL: missing --disable value: did not exit")
    return 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for check-doc-recipes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="run self-test suite")
    parser.add_argument("--root", type=Path, default=Path("."), help="root directory")
    parser.add_argument("--disable", action="append", default=[], help="disable a rule")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point for checking doc recipes."""
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    if args.self_test:
        return self_test()

    for rule in args.disable:
        if rule not in RULES:
            print("check-doc-recipes: unknown rule %r (rules: %s)" % (rule, ", ".join(RULES)), file=sys.stderr)
            return 2

    try:
        findings = run(args.root, tuple(args.disable))
    except GateError as exc:
        print("check-doc-recipes: error: %s" % exc, file=sys.stderr)
        return 2
    report(findings)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
