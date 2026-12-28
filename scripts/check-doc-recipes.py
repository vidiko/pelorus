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
                  Outside ``text`` blocks, each line that names such a
                  filter must be part of a command the gate reads, or the
                  gate stops (exit 2). It reads a command only if the line
                  starts with ``ffmpeg``, after assignments at most, so it
                  refuses ``sudo ffmpeg``, a path to ffmpeg, a filter chain
                  on its own and a comment line alike. It also refuses
                  each line before such a command that may join the next
                  line, except one that holds only assignments.

A line with three or more backticks or tildes in a row must open or close a
code block where the gate can read it: after nothing but spaces or tabs, and
with a language that starts with a letter if it opens one. Any other such line
stops the gate (exit 2), such as a fence behind a list marker or a block quote,
one shown inside another code block, or inline code. So does a code block
without a closing fence, and one that opens where HTML or front matter may
still be open: no fence counts there, so the gate would pair the wrong ones.
White space other than a space or a tab separates no words in sh, so it stops
the gate too, except in a comment or in a line of a ``text`` block that is no
``ffmpeg`` command. So does white space after a backslash at the end of a
command line, since the backslash then joins no lines.

Exit 0 clean, 1 findings, 2 the gate could not run or could not read a
document: a missing source, a document that is not UTF-8, an unreadable
constant, a refused form of recipe or code block, or an exemption that has
expired or matches nothing.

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
# A fence opener: its indentation, its marker and a language. Text after backticks
# holds no backtick; otherwise the line is inline code.
FENCE_RE = re.compile(r"^([ \t]*)(`{3,}(?=[^`]*$)|~{3,})[ \t]*[A-Za-z]")
MARKER_RE = re.compile(r"`{3}|~{3}")
# The opener of a block that holds printed text and no shell.
TEXT_FENCE_RE = re.compile(r"^[ \t]*(?:`+|~+)[ \t]*text(?:[ \t]|$)")
# What can open an HTML block in Markdown, what ends that block, and that end in
# words. Markdown wants the start at the start of the text; the gate takes it
# anywhere in the line, so it needs no list of the markers that may stand before
# it. Only ASCII letters match without case: Python alone also takes the long s
# (U+017F) for an s, and would end a script that Markdown leaves open.
HTML_FLAGS = re.IGNORECASE | re.ASCII
HTML_BLOCKS = [
    (re.compile(start, HTML_FLAGS), re.compile(end, HTML_FLAGS), words)
    for start, end, words in (
        ("<!--", "-->", "-->"),
        (r"<\?", r"\?>", "?>"),
        (r"<!\[CDATA\[", r"\]\]>", "]]>"),
        ("<![a-z]", ">", ">"),
        (r"<pre(?![\w-])", "</pre>", "</pre>"),
        (r"<script(?![\w-])", "</script>", "</script>"),
        (r"<style(?![\w-])", "</style>", "</style>"),
        (r"<textarea(?![\w-])", "</textarea>", "</textarea>"),
        ("</?[a-z]", r"^[ \t]*$", "a blank line"),
    )
]
FRONT_MATTER = "---"
# The characters that separate words in sh.
SHELL_BLANKS = " \t\n"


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
    comment starts at a # that begins a word outside quotes and is not escaped,
    so after a blank or an operator;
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
            word_start = ch in SHELL_BLANKS or ch in ";|&()<>"
    return len(text), quote, escaped


def strip_comment(line):
    """Drop a trailing shell comment (see shell_scan)."""
    return line[: shell_scan(line)[0]]


def refuse_other_blank(path, line_no, text):
    """Refuse shell ``text`` with a character that Python takes for white space
    and sh takes for part of a word, such as a no-break space: the gate would
    split words where sh does not."""
    for ch in text:
        if ch.isspace() and ch not in SHELL_BLANKS:
            raise GateError(
                "%s:%d: this line or the command that starts on it holds U+%04X, which"
                " separates no words in sh; write a space instead"
                % (path, line_no, ord(ch))
            )


def is_ffmpeg_start(line):
    words = strip_comment(line).split()
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
        words.pop(0)
    return bool(words) and words[0] == "ffmpeg"


def indentation(line):
    """The columns of whitespace before the text of ``line``."""
    text = line.expandtabs(4)
    return len(text) - len(text.lstrip(" "))


def doc_lines(text):
    """The lines of ``text`` as Markdown and bash count them. str.splitlines also
    splits at characters such as U+2028, which end no line for either."""
    return text.split("\n")


def closes_fence(line, opener):
    """Whether ``line`` closes the fence that ``opener``, a FENCE_RE match,
    opened: True, False, or None when that depends on the list around the fence.
    A closer has the same character, at least as many of them and nothing after
    them. Markdown allows opener and closer up to three columns each past the
    text of their container: the document at column 0 or a list item, whose text
    starts at column 2 or later. A line with text left of that column ends the
    list item and the fence with it. The gate does not read lists, so it asks
    for each column that fits the opener and answers only if all agree. An
    opener four or more columns in may also be text of a paragraph before it, and
    a deeper line may then open the fence, so only its own column closes it."""
    mark = line.strip(" \t")
    if not mark:
        return False
    marker = len(mark) >= len(opener.group(2)) and set(mark) == {opener.group(2)[0]}
    indent, depth = indentation(line), indentation(opener.string)
    if marker and depth >= 4 and indent != depth:
        return None
    answers = {
        None if indent < column else marker and indent <= column + 3
        for column in range(max(0, depth - 3), depth + 1)
        if column != 1
    }
    return answers.pop() if len(answers) == 1 else None


def refuse_stray_marker(path, at, line):
    """Refuse ``line``, which neither opens nor closes a code block, if it holds
    a fence marker: a reader of Markdown may see a fence there."""
    if MARKER_RE.search(line):
        raise GateError(
            "%s:%d: three backticks or tildes that open or close no code block the"
            " gate can read; open a block on its own line with a language that starts"
            " with a letter, such as text, close it in the same column with at least"
            " as many of the same character, and write other text without them"
            % (path, at + 1)
        )


def fence_end(path, lines, start, opener):
    """The index of the line that closes the fence ``opener`` on line ``start``."""
    for at in range(start + 1, len(lines)):
        closed = closes_fence(lines[at], opener)
        if closed is None:
            raise GateError(
                "%s:%d: this line may stand in the wrong column to close the code block"
                " opened on line %d, or may end the list item that holds it; put the closing"
                " fence in the same column as the opening one, and no text to the left"
                " of it" % (path, at + 1, start + 1)
            )
        if closed:
            return at
        refuse_stray_marker(path, at, lines[at])
    raise GateError("%s:%d: this code block has no closing fence" % (path, start + 1))


def track_open(line, at, still_open):
    """Update ``still_open``, the HTML and front matter that may be open after
    ``line``: a dict from what ends it to the index of the line that opened it.
    It may hold what Markdown has closed, never the reverse: an end counts only
    after the last start on its line, since text before a start ends nothing. A
    first line of three dashes may open front matter, which only some readers
    know."""
    for start, end, words in HTML_BLOCKS:
        after = 0
        for begin in start.finditer(line):
            still_open.setdefault(words, at)
            after = begin.end()
        if end.search(line, after):
            still_open.pop(words, None)
    if at == 0 and line.rstrip() == FRONT_MATTER:
        still_open[FRONT_MATTER] = at
    elif line == FRONT_MATTER:
        still_open.pop(FRONT_MATTER, None)


def refuse_open(path, at, still_open):
    """Refuse the code block on line ``at``: a reader may take it for HTML or
    front matter."""
    words = min(still_open, key=still_open.get)
    raise GateError(
        "%s:%d: this code block may open inside the HTML or front matter that starts"
        " on line %d, where inline code counts too; put its end, %s, before the block"
        % (path, at + 1, still_open[words] + 1, words)
    )


def fences(path, lines):
    """Yield (index of the first line, index after the last) of each fence's text."""
    i = 0
    still_open = {}
    while i < len(lines):
        opener = FENCE_RE.match(lines[i])
        if opener:
            if still_open:
                refuse_open(path, i, still_open)
            end = fence_end(path, lines, i, opener)
            yield i + 1, end
            i = end
        else:
            refuse_stray_marker(path, i, lines[i])
            track_open(lines[i], i, still_open)
        i += 1


def is_text_block(lines, start):
    """Whether the fence whose text starts at index ``start`` holds printed text."""
    return TEXT_FENCE_RE.match(lines[start - 1]) is not None


def parse_block(path, lines, start, end):
    """Return (comment_text, [(first_line_no, command_text, [line_nos])]) of the
    fence whose text is ``lines[start:end]``. A text block is no shell, but a line
    that starts with ffmpeg is read as a command there too."""
    is_shell = not is_text_block(lines, start)
    comments = []
    commands = []
    k = start
    while k < end:
        raw = lines[k]
        if raw.lstrip(SHELL_BLANKS).startswith("#"):
            comments.append(raw.lstrip(SHELL_BLANKS)[1:])
            k += 1
            continue
        if is_shell:
            refuse_other_blank(path, k + 1, strip_comment(raw))
        if "#" in raw:
            tail = raw[len(strip_comment(raw)) :]
            if tail.strip().startswith("#"):
                comments.append(tail.strip()[1:])
        if not is_ffmpeg_start(raw):
            k += 1
            continue
        text, nos = "", []
        while k < end:
            line = lines[k].rstrip(SHELL_BLANKS)
            if line != lines[k] and shell_scan(text + line)[2]:
                raise GateError(
                    "%s:%d: this line ends in a backslash and white space, which"
                    " joins no lines in sh; remove the white space after it"
                    % (path, k + 1)
                )
            text += line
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
        refuse_other_blank(path, nos[0], text)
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
# A line that passes no words and no open quote to the next one in sh: plain
# characters, variables, quotes that close again, and a comment. JOINED_ENV_RE is
# a line of assignments that a backslash joins to the next one. The lookahead
# takes each variable name whole: one that can be split in many ways makes the
# time to refuse a line grow exponentially.
SHELL_WORD = (
    r"""(?:[%s]|\$[A-Za-z_][A-Za-z0-9_]*(?![A-Za-z0-9_])|'[^']*'|"[^"\\$`]*")*"""
)
CLEAR_LINE_RE = re.compile(
    SHELL_WORD % r"A-Za-z0-9_./:,=+%@~^;|& \t-" + r"(?:(?<![^ \t])#.*)?"
)
JOINED_ENV_RE = re.compile(
    r"[ \t]*(?:[A-Za-z_][A-Za-z0-9_]*=%s[ \t]+)+\\"
    % (SHELL_WORD % "A-Za-z0-9_./:,=+%@~^-")
)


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
    lines = doc_lines(text)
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


def filter_lines(lines, start, end):
    """The numbers of the lines in ``lines[start:end]`` that name a frame-keeping
    filter. Quotes, backslashes, dollar signs and white space do not count, so a
    name that sh puts together from quoted parts is found too, on every line that
    holds a part of it. A name that needs the value of a variable, the output of
    a command or an escape code such as \\x6d is not found."""
    chars = [
        (ch, at + 1)
        for at in range(start, end)
        for ch in lines[at]
        if not ch.isspace() and ch not in "\\'\"$"
    ]
    plain = "".join(ch for ch, _ in chars)
    return {
        line_no
        for name in FRAME_FILTERS
        for found in re.finditer(name, plain)
        for _, line_no in chars[found.start() : found.end()]
    }


def unclear_line(lines, start, at, read_lines):
    """The number of the first of ``lines[start:at]`` that may pass words or an open
    quote to the line after it, or None. A line is clear if it is part of a command the gate has read
    (``read_lines``), if it has the form of CLEAR_LINE_RE, or if it holds nothing
    but assignments and a joining backslash. This is an allow-list: sh joins lines
    in too many ways to list, so a harmless line can count as unclear."""
    for k in range(start, at):
        if k + 1 in read_lines or CLEAR_LINE_RE.fullmatch(lines[k]):
            continue
        if not JOINED_ENV_RE.fullmatch(lines[k]):
            return k + 1
    return None


def refuse_unread_filters(path, lines, block, commands):
    """Refuse a line of the fence ``block``, (start, end), that names a
    frame-keeping filter outside the ``commands`` read from it. A shell can start
    ffmpeg in too many ways to list, so the rule goes by the name of the filter.
    Refuse a line before such a command, too, if the command may start there."""
    start, end = block
    if is_text_block(lines, start):
        return
    read_lines = {line_no for _, _, nos in commands for line_no in nos}
    named = filter_lines(lines, start, end)
    for first, _, nos in commands:
        if not named & set(nos):
            continue
        unclear = unclear_line(lines, start, first - 1, read_lines)
        if unclear:
            raise GateError(
                "%s:%d: a quote, a backslash or another special character may join"
                " this line to the ffmpeg command on line %d, so the gate could miss"
                " a part of that command; write this line plainly or move it to its"
                " own block" % (path, unclear, first)
            )
    unread = named - read_lines
    if unread:
        raise GateError(
            "%s:%d: this line names a filter that keeps frames, but it is in no"
            " command the gate reads; start the command with ffmpeg, or put a"
            " fragment, output, source code or a command of another program in a"
            " text block" % (path, min(unread))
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
    """Findings of the extra-hw-frames rule for one ``recipe`` of parse_block.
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
    lines = doc_lines(text)
    if "extra-hw-frames" not in off:
        refuse_redirected_blocks(path, text, today)
    for start, end in fences(path, lines):
        comments, commands = parse_block(path, lines, start, end)
        if "extra-hw-frames" not in off:
            refuse_unread_filters(path, lines, (start, end), commands)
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
    lines = doc_lines(text)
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


def read_document(path, rel):
    """The text of a document without a byte order mark, which Markdown skips."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GateError("%s: not UTF-8: %s" % (rel, exc)) from exc
    except OSError as exc:
        raise GateError("%s: cannot be read: %s" % (rel, exc.strerror)) from exc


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


def check_document(path, rel, consts, off, today=None):
    """Every finding in the document at ``path``."""
    text = read_document(path, rel)
    findings = check_recipes(rel, text, consts, off, today)
    return findings + check_table(rel, text, consts, off)


def run(root, off, today=None):
    consts = load_constants(root)
    today = today or datetime.date.today()
    findings = []
    paths = doc_files(root)
    refuse_unscanned_entries([str(path.relative_to(root)) for path in paths])
    for path in paths:
        rel = str(path.relative_to(root))
        findings += check_document(path, rel, consts, off, today)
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
    failures += self_test_other_blanks()
    failures += self_test_fences()
    failures += self_test_unclear_fences()
    failures += self_test_stray_markers()
    failures += self_test_line_ends()
    failures += self_test_html()
    failures += self_test_entry_tables()
    failures += self_test_block_exemptions()
    failures += self_test_unread_names()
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
        failures += self_test_run_date(root)
        failures += self_test_broken_sources(root)
    return failures + self_test_disable_arg()


def self_test_run_date(root):
    """The date given to run() reaches the block exemptions of each document."""
    for entry in EXCEPTIONS + BLOCK_EXEMPTIONS:
        (root / entry[0]).parent.mkdir(parents=True, exist_ok=True)
        (root / entry[0]).write_text("", encoding="utf-8")
    try:
        run(root, (), datetime.date.max)
        got = "accepted"
    except GateError as exc:
        got = str(exc)
    if "block exemption expired" in got:
        return 0
    print("self-test FAIL: run ignores its date: got %r" % got)
    return 1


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
        ("ffmpeg -i a\u00a0#1 o.mkv", None),
    ):
        got = strip_comment(line)
        if got != (line if want is None else want):
            failures += 1
            print("self-test FAIL: strip_comment(%r) = %r" % (line, got))
    return failures


def self_test_other_blanks():
    """White space that separates no words in sh stops the gate inside a command,
    where it could hide the rest of a recipe, and passes inside a comment."""
    failures = 0
    rest = "-vf hwdownload -c:v hevc_nvenc o.mkv"
    for blank in "\u00a0\u2028\u3000\x0b\x1c\x85":
        for name, lines, at in (
            ("before a #", ("ffmpeg -i a%s#b " % blank + rest,), 2),
            ("in an assignment", ("A=a%sb ffmpeg -i a " % blank + rest,), 2),
            ("after a backslash", ("ffmpeg -i a \\" + blank, rest), 2),
            ("in front of a comment", (blank + "# a", "ffmpeg -i a b"), 2),
            ("on the last line", ("ffmpeg \\", "-i a \\" + blank, rest), 2),
            ("on a later line", ("", "ffmpeg -i a \\", "b%s#c " % blank + rest), 3),
            ("after quoted lines", ("ffmpeg -i 'a", "#' b%s#c " % blank + rest), 2),
            ("in comments", ("# a%sb" % blank, "ffmpeg -i a b # a%sb" % blank), None),
        ):
            try:
                check_recipes("t.md", fence(*lines), SELF_CONSTS, ())
                got = "accepted"
            except GateError as exc:
                got = str(exc)
            want = "accepted" if at is None else "t.md:%d: this line or" % at
            if not got.startswith(want):
                failures += 1
                print("self-test FAIL: U+%04X %s: got %r" % (ord(blank), name, got))
    return failures


def self_test_backslash_blank():
    """A backslash joins two lines only as the last character of the first: with
    a blank after it sh ends the command there, so the gate stops."""
    failures = 0
    rest = "-vf hwdownload -c:v hevc_nvenc o.mkv"
    for name, lines, at in (
        ("a space", ("ffmpeg -i a \\ ", rest), 2),
        ("a tab", ("ffmpeg -i a \\\t", rest), 2),
        ("a later line", ("ffmpeg \\", "-i a \\  ", rest), 3),
        ("the last line", ("ffmpeg -i a o.mkv \\ ",), 2),
        ("double quotes", ('ffmpeg -i "a \\ ', 'b" o.mkv'), 2),
        ("three backslashes", ("ffmpeg -i a \\\\\\ ", rest), 2),
        ("two backslashes", ("ffmpeg -i a \\\\ ", "o.mkv"), None),
        ("single quotes", ("ffmpeg -i 'a \\ ", "b' o.mkv"), None),
        ("a later quoted line", ("ffmpeg -i 'a", "b \\ ", "c' o.mkv"), None),
        ("a comment", ("ffmpeg -i a o.mkv # b \\ ", "c"), None),
        ("no backslash", ("ffmpeg -i a o.mkv ", "c"), None),
    ):
        try:
            check_recipes("t.md", fence(*lines), SELF_CONSTS, ())
            got = "accepted"
        except GateError as exc:
            got = str(exc)
        want = "accepted" if at is None else "t.md:%d: this line ends in a" % at
        if not got.startswith(want):
            failures += 1
            print("self-test FAIL: backslash and blank, %s: got %r" % (name, got))
    return failures


def self_test_unread_lines():
    """The refusal names the first line that holds a part of an unread name, or
    the line that may join the next one."""
    failures = 0
    name = "pelorus_mc_vulkan"
    for lines, at in (
        (("# a", name, "# b", name), 3),
        (("# a", "x pelorus_\\", "mc_vulkan"), 3),
        (("ffmpeg -i a pelorus_", "mc_vulkan"), 3),
        (("ffmpeg -i a o.mkv", "x pelo\\", "rus_mc_\\", "vulkan"), 3),
        (("echo a", "echo 'a", "ffmpeg -i a -vf %s o.mkv" % name), 3),
    ):
        text = "a quote" if lines[-1].endswith("o.mkv") else "this line names"
        try:
            check_recipes("t.md", fence(*lines), SELF_CONSTS, ())
            got = "accepted"
        except GateError as exc:
            got = str(exc)
        if not got.startswith("t.md:%d: %s" % (at, text)):
            failures += 1
            print("self-test FAIL: unread name in %r: got %r" % (lines, got))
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
        ("make\n```\n```sh\n>x ffmpeg %s" % hw, "refused"),
        (">x ffmpeg -i a o.mkv", []),
        (">x other %s" % hw, "refused"),
        ("make >x\nffmpeg %s" % hw, "refused"),
        ("A=$b >x \\\n ffmpeg %s" % hw, "refused"),
        ("# decode -> encode\nffmpeg %s" % hw, "refused"),
        ("ffmpeg %s\n# decode -> encode" % hw, "refused"),
        ("# decode -> encode\nffmpeg -i a o.mkv", []),
        ("make ffmpeg >x\n```\n```sh\nffmpeg %s" % hw, found),
        ("A=1 ffmpeg %s" % hw, found),
    )


def unread_name_cases():
    """(command, rules found or "refused"): a line that names a frame-keeping
    filter counts only inside a command the gate has read, however the line
    spells the command or the name."""
    mc = "-hwaccel vulkan -i a -vf pelorus_mc_vulkan=async_depth=4 o.mkv"
    denoise = "-hwaccel vulkan -i a -vf pelorus_denoise_vulkan o.mkv"
    good = "ffmpeg -extra_hw_frames 4 -i a -vf pelorus_mc_vulkan=async_depth=4 o.mkv"
    starts = (
        *("./ffmpeg", "/usr/bin/ffmpeg", "~/bin/ffmpeg", "$ ffmpeg", "# ffmpeg"),
        *('"ffmpeg"', "'ffmpeg'", "f\\fmpeg", 'ff"m"peg', "ff\\\nmpeg", "$FFMPEG"),
        *("sudo ffmpeg", "timeout 9 ffmpeg", "env A=1 ffmpeg", "time ffmpeg"),
        *("cat a | ffmpeg", "cd b && ffmpeg", "cd b; ffmpeg", "(ffmpeg", "! ffmpeg"),
        *("if ffmpeg", "x=$(ffmpeg", "A='1 2' ffmpeg", "ffmpeg.exe", "ffplay"),
    )
    other = "other -vf %s o.mkv"
    return (
        *(("%s %s" % (start, mc), "refused") for start in starts),
        ("sudo ffmpeg %s" % denoise, "refused"),
        ("%s\nsudo ffmpeg %s" % (good, mc), "refused"),
        ("sudo ffmpeg %s\n%s" % (mc, good), "refused"),
        ("sudo ffmpeg \\\n%s" % mc, "refused"),
        ('sudo ffmpeg -vf "null,\npelorus_mc_vulkan" o.mkv', "refused"),
        ("%s\n# pelorus_mc_vulkan keeps 2 frames" % good, "refused"),
        (other % 'pelorus_"mc"_vulkan', "refused"),
        (other % "pelorus_'mc'_vulkan", "refused"),
        (other % "pelorus_\\mc_vulkan", "refused"),
        (other % "pelorus_\\\nmc_vulkan", "refused"),
        (other % "pelorus_denoise_\\\nvulkan", "refused"),
        (other % "pelorus_$'mc'_vulkan", "refused"),
        (other % 'pelorus_$"denoise"_vulkan', "refused"),
        (other % "'pelorus_ mc\t_vulkan'", "refused"),
        (other % "pelorus_deband_vulkan", []),
        ("%s # pelorus_mc_vulkan" % good, []),
        (good.replace("mc_v", "mc_\\\nv"), []),
        ("sudo ffmpeg -hwaccel vulkan -i a o.mkv", []),
    )


def unclear_line_cases():
    """(command, rules found or "refused"): lines before a recipe that may join
    the next one, and lines that cannot."""
    good = "ffmpeg -extra_hw_frames 4 -i a -vf pelorus_mc_vulkan=async_depth=4 o.mkv"
    return (
        ("$FF -hwaccel vulkan \\\n%s" % good, "refused"),
        ("$FF -hwaccel cuda \\\n%s" % good.replace("mc_v", "mc_\\\nv"), "refused"),
        ("$FF \\\nA=1 \\\n%s" % good, "refused"),
        ("ffmpeg\\\n -hwaccel cuda \\\n%s" % good, "refused"),
        ("$FF -metadata t='x\ny' -hwaccel cuda \\\n%s" % good, "refused"),
        ("$FF -metadata t='x\n# y' -hwaccel cuda \\\n%s" % good, "refused"),
        ("$FF -hwaccel cuda x\\\n#y \\\n%s" % good, "refused"),
        ("echo 'a\n%s" % good, "refused"),
        ("echo 'a\nb'\n%s" % good, "refused"),
        ("echo a \\\\\n%s" % good, "refused"),
        ("A='x\ny' \\\n%s" % good, "refused"),
        ("A=1;sudo \\\n%s" % good, "refused"),
        ("A=1 sudo \\\n%s" % good, "refused"),
        ("A=$(ffmpeg \\\n%s" % good, "refused"),
        *(
            ("%s# '\n$FF -metadata t='x\n #' -metadata c=\\\n%s" % (a, good), "refused")
            for a in ("true;", "true|", "true&", "(true)", "ffmpeg -i a o.mkv;")
        ),
        ("$FF -metadata t=$'a\\'\n #' -metadata c=\\\n%s" % good, "refused"),
        ("$FF -metadata t=${A:-x\n%s" % good, "refused"),
        ("a=(ffmpeg -hwaccel cuda\n%s" % good, "refused"),
        ("`echo ffmpeg\n%s" % good, "refused"),
        ("echo a)\n%s" % good, "refused"),
        ("ls%s *\n%s" % (" $OUTPUT_DIRECTORY" * 40, good), "refused"),
        ("A=%s* \\\n%s" % ("$OUTPUT_DIRECTORY" * 40, good), "refused"),
        ("ls $OUTPUT_DIRECTORY/$A.$B |\n%s" % good, []),
        ("echo a#'\n%s" % good, "refused"),
        ("export A=\"b c\" B='d'; cd $C && ls -l | wc # don't\n\n%s" % good, []),
        ("ffmpeg -i a -metadata \\\n t='x\ny' o.mkv # don't\n%s" % good, []),
        ("A='x y' B=\"$\" \\\n%s" % good, "refused"),
        ("A='x y' B=$C \\\n%s" % good, []),
        ("$FF -hwaccel vulkan \\\nffmpeg -i a o.mkv", []),
        ("B=2 \\\nA=1 \\\n%s" % good, []),
        ("# a comment, don't \\\n%s" % good, []),
        ("A=1 \\\n%s" % good, []),
    )


def self_test_unread_names():
    """The refusal names the line, and a text block may hold any line."""
    failures = 0
    line = "  pelorus_mc_vulkan: 3 frames"
    tick = "`" * 3
    for opener, want in (
        (tick + "bash", "t.md:4: "),
        (tick + "console", "t.md:4: "),
        (tick + "textile", "t.md:4: "),
        (tick + "text", ""),
        (tick + "text title", ""),
        (tick + " text", ""),
        ("~~~text", ""),
    ):
        text = "\n".join(("a", opener, "# b", line, opener[:3]))
        try:
            check_recipes("t.md", text, SELF_CONSTS, ())
            got = ""
        except GateError as exc:
            got = str(exc)
        if not got.startswith(want) or bool(got) != bool(want):
            failures += 1
            print("self-test FAIL: a filter name after %r: got %r" % (opener, got))
    for opener, blank, want in (
        (tick + "bash", "3\u00a0frames", True),
        (tick + "text", "3\u00a0frames", False),
        (tick + "bash", "ffmpeg 3\u00a0frames", True),
        (tick + "text", "ffmpeg 3\u00a0frames", True),
    ):
        text = "\n".join((opener, blank, tick))
        try:
            check_recipes("t.md", text, SELF_CONSTS, ())
            refused = False
        except GateError as exc:
            refused = str(exc).startswith("t.md:2: ")
        if refused != want:
            failures += 1
            print("self-test FAIL: %r after %r: %s" % (blank, opener, refused))
    return failures + self_test_unread_lines() + self_test_backslash_blank()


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
    opener = tick + "sh"
    return (
        ("tilde fence", (tilde + "bash", bad, tilde), [2]),
        ("tilde fence, longer closer", (tilde + " sh", bad, tilde + "~  "), [2]),
        ("closer with a tab after it", (opener, bad, tick + "\t"), [2]),
        ("tilde fence, backtick in its text", (tilde + "a`b", bad, tilde), [2]),
        (
            "list fence",
            ("- a", "", "    " + tick + "bash", "      " + bad, "    " + tick),
            [4],
        ),
        ("closer left of a one-column opener", (" " + opener, bad, tick), [2]),
        ("closer one column deeper", ("  " + opener, "  " + bad, "   " + tick), [2]),
        ("closer three columns deeper", (opener, bad, "   " + tick), [2]),
        (
            "a tab is four columns wide",
            ("- a", "\t" + opener, "\t" + bad, "    " + tick),
            [3],
        ),
        ("two backticks are no fence", ("``x``", "~~x~~"), []),
        ("U+2028 ends no line", (opener, "# a\u2028b", bad, tick), [3]),
    )


def stray_marker_cases():
    """(name, lines, number of the line refused for its fence marker)."""
    tick, tilde = "`" * 3, "~" * 3
    opener = tick + "sh"
    after = {
        "text after it": tick + "x",
        "a no-break space after it": tick + "\u00a0",
        "a no-break space before it": "\u00a0" + tick,
        "four columns deeper": "    " + tick,
        "behind a tab": "\t" + tick,
        "tildes in a backtick fence": tilde,
        "behind text": "echo " + tick,
        "in a list": "- " + tick,
        "another opening fence": opener,
    }
    before = {
        "bullet": "- " + tick + "bash",
        "plus": "+ " + tilde,
        "number": "1. " + tick,
        "nested list": "- 1) " + tick,
        "block quote": "> " + tick,
        "quote in a list": "- > " + tilde + "bash",
        "inline code": "a " + tick + "x" + tick,
        "inline code at the start": tick + "x" + tick,
        "HTML comment": "<!-- " + tick,
        "no-break space": "\u00a0" + opener,
        "after U+2028": "a\u2028" + opener,
        "no language": tick,
        "no language, tildes": tilde + "~",
        "a digit for a language": tick + "1",
        "a no-break space before the language": tick + "\u00a0sh",
    }
    return (
        *((name, (opener, line, tick), 2) for name, line in after.items()),
        *((name, (line, "a", tick), 1) for name, line in before.items()),
        ("backticks in a tilde fence", (tilde + "sh", "a", tick, tilde), 3),
        ("three backticks in a fence of four", ("`" + opener, tick, "`" + tick), 2),
        (
            "three tildes in a fence of four",
            ("~" + tilde + "sh", tilde, "~" + tilde),
            2,
        ),
        ("three columns deeper than one", (" " + opener, "    " + tick, tick), 2),
        ("seven columns in", ("   " + opener, " " * 7 + tick, "   " + tick), 2),
        ("after a code block", (opener, "a", tick, "- " + tick), 4),
        ("fences in HTML comments", ("<!--", tick, "-->", tick, "a", tick), 2),
    )


def self_test_stray_markers():
    """A fence marker outside the forms the gate reads stops it, by line, with
    the budget rule on or off, and so does a fence that is never closed."""
    failures = 0
    tick = "`" * 3
    cases = [(*case, "three backticks or tildes") for case in stray_marker_cases()]
    for name, lines, at in (
        ("open fence", (tick + "sh", "a"), 1),
        ("open fence after a closed one", (tick + "sh", "a", tick, "", tick + "sh"), 5),
    ):
        cases.append((name, lines, at, "no closing fence"))
    for name, lines, at, want in cases:
        for off in ((), ("extra-hw-frames",)):
            try:
                check_recipes("t.md", "\n".join(lines), SELF_CONSTS, off)
                got = "accepted"
            except GateError as exc:
                got = str(exc)
            if not got.startswith("t.md:%d: " % at) or want not in got:
                failures += 1
                print("self-test FAIL: %s, %s off: got %r" % (name, off, got))
    return failures


def unclear_fence_cases():
    """(name, opener indentation, third line): that line may be too deep to close
    the fence, or may end the list item around it."""
    tick = "`" * 3
    return (
        ("closer four columns in", 3, "    " + tick),
        ("closer three columns deeper", 4, " " * 7 + tick),
        ("closer one column deeper than four", 4, " " * 5 + tick),
        ("closer left of the opener", 4, " " + tick),
        ("closer left of every list", 6, tick),
        ("text left of a list item", 2, "x"),
        ("text one column left", 4, "   x"),
        ("no-break spaces left of a list item", 2, "\u00a0\u00a0x"),
    )


def self_test_unclear_fences():
    """A line that ends a fence only in some lists stops the gate, with the
    budget rule on or off, and the message names it."""
    failures = 0
    for name, opener, line in unclear_fence_cases():
        text = "\n".join((" " * opener + "```sh", "", line, " " * opener + "```"))
        for off in ((), ("extra-hw-frames",)):
            try:
                check_recipes("t.md", text, SELF_CONSTS, off)
                got = "accepted"
            except GateError as exc:
                got = str(exc)
            if not got.startswith("t.md:3: ") or "on line 1, or" not in got:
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


def html_cases():
    """(name, lines before a code block, line of the HTML that may hold it or None)."""
    return (
        ("comment", ("<!--", ""), 1),
        ("comment after text", ("a", "a <!-- b", ""), 2),
        ("comment in a list", ("- <!--", ""), 1),
        ("comment in a footnote", ("[^1]: <!--", ""), 1),
        ("comment with a tag in it", ("<!--", "</pre>", ""), 1),
        ("instruction", ("<?a", ">", ""), 1),
        ("CDATA", ("<![CDATA[", ">", ""), 1),
        ("declaration", ("<!DOCTYPE", ""), 1),
        ("pre", ("<PRE>", ""), 1),
        ("pre, other end", ("<pre>", "</script>", ""), 1),
        ("script", ("<script>", ""), 1),
        ("style", ("<style>", ""), 1),
        ("textarea", ("<textarea>", ""), 1),
        ("long s ends no script", ("<script>", "</\u017fcript>", ""), 1),
        ("long s ends no style", ("<style>", "</\u017ftyle>", ""), 1),
        ("dotless i ends no script", ("<script>", "</scr\u0131pt>", ""), 1),
        ("dotted I ends no script", ("<script>", "</SCR\u0130PT>", ""), 1),
        ("tag", ("", "<div>"), 2),
        ("end tag", ("</div>",), 1),
        ("no-break space is no blank line", ("<div>", "\u00a0"), 1),
        ("two open", ("<pre>", "<!--", "</pre>", ""), 2),
        ("two still open", ("<pre>", "<!--", ""), 1),
        ("end before the start", ("a --> <!--", ""), 1),
        ("end in a footnote label", ("[^-->]: <!--", ""), 1),
        ("comment in a footnote label", ("[^<!---->]: <!--", ""), 1),
        ("two tags", ("<div>", "<p>"), 1),
        ("front matter", ("---", "a: |"), 1),
        ("front matter, end with a blank", ("--- ", "--- "), 1),
        ("front matter, other end", ("---", "..."), 1),
        ("closed front matter", ("---", "a: b", "---"), None),
        ("three dashes later", ("a", "", "---"), None),
        ("closed comment", ("<!-- a -->",), None),
        ("two closed comments", ("<!-- a --> <!-- b -->",), None),
        ("closed later", ("<!--", "a", "-->"), None),
        ("closed instruction", ("<?a ?>",), None),
        ("closed CDATA", ("<![CDATA[ ]]>",), None),
        ("closed declaration", ("<!DOCTYPE a>",), None),
        ("closed pre", ("<pre>", "</PRE>", ""), None),
        ("closed script", ("<script>", "</script>", ""), None),
        ("closed style", ("<style>", "</style>", ""), None),
        ("closed textarea", ("<textarea>", "</textarea>", ""), None),
        ("tag that starts like pre", ("a <prefix>", ""), None),
        ("tag, then a blank line", ("<div>", " \t"), None),
        ("HTML inside an earlier block", ("```sh", "<!--", "```"), None),
    )


def self_test_html():
    """Refuse a code block that may open inside HTML, and read every other."""
    failures = 0
    for name, before, want in html_cases():
        lines = [*before, "```sh", "a", "```"]
        try:
            got = list(fences("t.md", lines))[-1]
        except GateError as exc:
            got = str(exc)
        start = "t.md:%d: this code block may open inside" % (len(before) + 1)
        if want is None:
            ok = got == (len(before) + 1, len(before) + 2)
        else:
            ok = got[: len(start)] == start and " line %d," % want in got
        if not ok:
            failures += 1
            print("self-test FAIL: HTML before a block: %s: got %r" % (name, got))
    return failures


def self_test_line_ends():
    """U+2028 ends no line for any reader of a document, so findings after it
    keep their line number, and a byte order mark hides no fence."""
    head = "a\u2028b\n"
    recipe = fence("ffmpeg -i a \\", "-vf hwdownload -c:v hevc_nvenc o.mkv")
    arrow = fence("# a -> b", "ffmpeg -hwaccel x -i a b")
    failures = 0
    try:
        check_recipes("t.md", head + arrow, SELF_CONSTS, ())
        refused = "accepted"
    except GateError as exc:
        refused = str(exc)
    found = check_recipes("t.md", head + recipe, SELF_CONSTS, ())
    table = check_table("t.md", head + case_table(9, 4, 3, 5), SELF_CONSTS, ())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "t.md"
        path.write_bytes(b"\xef\xbb\xbf" + recipe.encode())
        marked = check_document(path, "t.md", SELF_CONSTS, ())
        path.write_bytes(b"\xff")
        broken = []
        for source in (path, Path(tmp)):
            try:
                broken.append(str(check_document(source, "t.md", SELF_CONSTS, ())))
            except GateError as exc:
                broken.append(str(exc))
    for name, ok in (
        ("block rule", refused.startswith("t.md:3: ")),
        ("recipe rule", [row[1] for row in found] == [4]),
        ("table rule", [row[1] for row in table] == [6]),
        ("byte order mark", [row[1] for row in marked] == [3]),
        ("bytes that are not UTF-8", broken[0].startswith("t.md: not UTF-8")),
        (
            "a document that cannot be read",
            broken[1].startswith("t.md: cannot be read"),
        ),
    ):
        if not ok:
            failures += 1
            print("self-test FAIL: line ends: %s" % name)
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
    later = fence(*body) + "\n" + fence("# c -> d", body[1])
    try:
        refuse_redirected_blocks("a.md", later, day, table)
        got = "accepted"
    except GateError as exc:
        got = str(exc)
    if not got.startswith("a.md:7: <"):
        failures += 1
        print("self-test FAIL: block after an exempt one: got %r" % got)
    try:
        check_recipes(BLOCK_EXEMPTIONS[0][0], "", SELF_CONSTS, (), datetime.date.max)
        got = "accepted"
    except GateError as exc:
        got = str(exc)
    if "block exemption expired" not in got:
        failures += 1
        print("self-test FAIL: check_recipes ignores its date: got %r" % got)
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
        *unread_name_cases(),
        *unclear_line_cases(),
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
