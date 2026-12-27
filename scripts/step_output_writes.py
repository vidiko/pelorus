# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Decide whether the shell text of a workflow step writes a named step output.

Used by scripts/check-step-outputs.py. A write is `NAME=` or `NAME<<` in text
that reaches the file `$GITHUB_OUTPUT`:

- a command or pipeline redirected to it, or piped into `tee`;
- a here-document, or a `{ }`, `( )`, loop, `if` or `case` block, redirected
  to it;
- a file that the step wrote before and then copies into it;
- a repository script that is run (not only named) and either opens
  `GITHUB_OUTPUT` itself or has its standard output redirected to it.

Only PRINTERS print their arguments, and only PASSERS pass on what they read from
a pipe, a file or a here-document. Any other command counts for nothing. What a
filter such as `grep` changes or drops is not worked out. Python source is read by
scripts/python_output_writes.py.

Text sent elsewhere (another file, `$GITHUB_ENV`, standard output or error), a
shell variable and a comment are no writes. The last redirect of standard output
counts, and in nested blocks the innermost one. A copied file counts with what
was written above the copy. Output names ignore case, as the runner does.

This reads text, it does not run it: a write that can never execute still
counts, a file that is overwritten before the copy still counts, a key that
follows `echo -n` on the same line still counts, and a form
not listed above is reported as missing. Script paths start in the working
directory of the step. A step that runs `cd` or `pushd`, or whose working
directory is an expression or an absolute path, has no known one: the output of
a script it runs is reported as missing.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import pathlib
import posixpath
import re

from output_keys import LINE_START, has_key
from python_output_writes import python_writes

# Stands in the masked text where a here-document was; `\s` matches it.
BODY_MARK = "\x1d"
HEREDOC_RE = re.compile(r"<<(?!<)(-?)[ \t]*(?:'([\w.-]+)'|\"([\w.-]+)\"|\\?([\w.-]+))")
SEPARATOR_RE = re.compile(r";;|;|&&|\|\||(?<![<>&|])&(?![>&])")
# `1>` is standard output, and so is `v=1>`: only a separate number is a descriptor.
STDOUT_RE = re.compile(
    r"(?:&|(?:(?<=\s)|^)1|[^\s\d;|&()<>]\d+|(?<![0-9&<>]))>>?(?![>&(])\|?[ \t]*"
)
STDOUT_DUP_RE = re.compile(r"(?:(?:(?<=\s)|^)1|(?<![0-9&<>]))>&")
STDIN_RE = re.compile(r"(?<![0-9<])<(?![<&(])[ \t]*")
REDIRECT_RE = re.compile(r"(?:&|(?:(?<=\s)|^)\d+)?[<>]+[&|]?[ \t]*")
WORD_RE = re.compile(r"(?:\"[^\"]*\"|'[^']*'|\\.|[^\s;|&<>()\"'\\])+")
WORD_OR_BRACE_RE = re.compile(r"\(|" + WORD_RE.pattern)
COUNT_RE = re.compile(r"\+?[0-9]+")  # as in `head -n 3` and `tail -n +2`
LINK_RE = re.compile(r"(?<![\w.$-])ln(?![\w.=-])")
# `cd -P`, or with `set` the options `-P`, `-eP` and `-o physical`.
PHYSICAL_RE = re.compile(r"-[A-Za-z]*P[A-Za-z]*")
SHELL_RE = re.compile(r"(?:.*/)?(?:ba)?sh")
# Gives a shell its options, whatever its own `-P` or `+P` says.
MODE_VARIABLE = "SHELLOPTS"
# A name with `..` behind it: `alias/../t.out`, not `../t.out` or `./../t.out`.
NAME_PARENT_RE = re.compile(r"(?:\A|/)(?!\.{1,2}/)[^/]+/+(?:\./+)*\.\.(?:/|\Z)")
PIPE_RE = re.compile(r"(?<!>)\|&?")
# A blank for Python, such as a no-break space, that is plain text for YAML and bash.
# The private character U+F0000 marks each of them, so it is marked itself, too.
TEXT_BLANK_RE = re.compile("[^\\S \\t\\r\\n]|\U000f0000")
PLAIN_START = 0xF0000
# What `plain_blanks` writes for one character.
PLAIN_BLANK_RE = re.compile("\U000f0000(.)")
# A group of single-letter options of a shell; `-o` and `-O` take the next word each.
SHELL_OPTIONS_RE = re.compile(r"[-+][A-Za-z]+")
SHELL_FILE_OPTIONS = frozenset({"rcfile", "init-file"})
# The long options of bash 5.3. They count with one dash or two, before the others.
SHELL_LONG_OPTIONS = SHELL_FILE_OPTIONS | frozenset(
    "debug debugger dump-po-strings dump-strings help login noediting noprofile norc "
    "posix pretty-print protected restricted verbose version wordexp".split()
)
ASSIGN_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
OUTPUT_ALIAS_RE = re.compile(
    r"^\s*(?:(?:export|local|readonly|declare)\s+)?([A-Za-z_]\w*)="
    r"[\"']?\$\{?GITHUB_OUTPUT\}?[\"']?\s*$"
)
ESCAPED_RE = re.compile(r"\\[\\\n]")
LITERAL_ASSIGN_RE = re.compile(r"([A-Za-z_]\w*)=([\w.-]+)")
INTERPRETER_RE = re.compile(r"(?:.*/)?(?:python(?:3(?:\.\d+)?)?|bash|sh)")
PYTHON_RE = re.compile(r"(?:.*/)?python(?:3(?:\.\d+)?)?")
REPO_SCRIPT_RE = re.compile(r"[A-Za-z0-9_.-][A-Za-z0-9_./-]*\.(?:py|sh|bash)")
# Words that come before the command a shell statement runs.
LEAD_WORDS = frozenset(
    "if then elif else while until do ! { ( time exec command env".split()
)
DECLARE_WORDS = frozenset({"export", "local", "readonly", "declare", "typeset"})
BLOCK_OPENERS: dict[str, frozenset[str]] = {
    ")": frozenset({"("}),
    "}": frozenset({"{"}),
    "done": frozenset({"for", "while", "until", "select"}),
    "fi": frozenset({"if"}),
    "esac": frozenset({"case"}),
}
OPENERS = frozenset().union(*BLOCK_OPENERS.values())
BLOCK_TOKEN_RE = re.compile(r"[()|]|[^\s()|<>&;]+")
# Only these commands count as printing their arguments.
PRINTERS = frozenset({"echo", "printf"})
# Only these commands count as passing on what they read, and how many arguments
# they take before the first one that names a file. A number is an option value.
PASSERS = {
    "cat": 0,
    "sort": 0,
    "uniq": 0,
    "head": 0,
    "tail": 0,
    "sed": 1,
    "grep": 1,
    "awk": 1,
    "tr": 2,
    "tee": 1000,
}
# Where the text of a line starts in the arguments of `echo` or a `printf` format.
PRINT_START = (
    r"(?:\A\s*(?:-[neE]+\s+)*|^|\\n)(?:\$?[\"'])?(?:\$\((?:echo|printf)\s+[\"']?)?"
)
FIELD_RE = re.compile(r"%(%|[^%A-Za-z]*[A-Za-z])((?:=|<<)?)")
# Text whose `\n` the shell turns into a line break before it is printed.
ESCAPES_RE = re.compile(r"\$'|\$\((?:printf|echo\s+-[nE]*e)\s")
ECHO_ESCAPES_RE = re.compile(r"\s*(?:-[nE]+\s+)*-[nE]*e")
MASK = "\0"


@dataclass(frozen=True)
class Place:
    """Where a step runs: the repository, and the directory in it (None: not known).

    PHYSICAL: its environment starts each shell as `bash -P` does.
    """

    root: pathlib.Path
    directory: str | None = ""
    physical: bool = False


@dataclass
class Body:
    """A here-document: its closing word, `<<-` or not, quoted word or not, its text."""

    word: str
    dashed: bool
    literal: bool
    text: str = ""


@dataclass
class Command:
    """One shell statement: raw text, same-length text with quotes masked, bodies."""

    text: str
    flat: str
    bodies: list[Body] = field(default_factory=list)
    # Where the text after the last `case` pattern starts.
    pattern_end: int = 0
    # For one stage: where it starts in its statement.
    offset: int = 0
    # What ended the statement: "" for a line end.
    separator: str = ""
    # True when it runs in the background, so in a subshell.
    background: bool = False


@dataclass
class Writer:
    """The place of a statement in the script, and its stages that reach a file."""

    index: int
    stages: list[Command]


@dataclass
class Block:
    """A block: its first and last statement, and the text after it."""

    start: int
    end: int
    tail: Command
    # True for `( )` and in a pipeline: a `cd` inside ends with the block.
    subshell: bool = False


def _close_or_open(ch: str, top: str, stack: list[str]) -> None:
    """Update the quote stack for one character outside single and double quotes."""
    if ch == top:
        stack.pop()
    elif ch in "'\"`":
        stack.append(ch)
    elif ch == "(" and top:
        stack.append(")")


def _quote_step(text: str, i: int, stack: list[str]) -> int:
    """Advance the quote stack at text[i]; return how many characters were read."""
    ch = text[i]
    top = stack[-1] if stack else ""
    if ch == "\\" and top != "'":
        return 2
    if top in ("'", "$'"):
        if ch == "'":
            stack.pop()
        return 1
    if text.startswith("$(", i):
        stack.append(")")
        return 2
    if top == '"':
        if ch == '"':
            stack.pop()
        return 1
    if text.startswith("$'", i):
        # ANSI-C quoting: unlike in '...', a backslash escapes the quote.
        stack.append("$'")
        return 2
    _close_or_open(ch, top, stack)
    return 1


def _goes_on(body: Body, lines: list[str]) -> bool:
    """True when the last of LINES ends in a backslash that joins the next line to it."""
    last = lines[-1] if lines and not body.literal else ""
    return (len(last) - len(last.rstrip("\\"))) % 2 == 1


def _join_lines(match: re.Match[str]) -> str:
    """Return a backslash pair as it is, nothing for a backslash and a line end."""
    return "" if match.group(0) == "\\\n" else match.group(0)


def _read_bodies(text: str, i: int, bodies: list[Body]) -> int:
    """Fill the here-documents whose text starts at text[i]; return the next index."""
    for body in bodies:
        lines: list[str] = []
        for _ in range(text.count("\n", i) + 1):
            if i >= len(text):
                break
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line = text[i:end].lstrip("\t") if body.dashed else text[i:end]
            i = end + 1
            if line == body.word and not _goes_on(body, lines):
                break
            lines.append(line)
        body.text = "\n".join(lines) + "\n"
        if not body.literal:
            body.text = ESCAPED_RE.sub(_join_lines, body.text)
    return i


def _is_shift(line: str) -> bool:
    """True when `<<` after LINE, without its quoted text, is the operator of `(( ))`."""
    return line.rfind("((") > line.rfind("))")


class Splitter:
    """The state of `split_script`: where it reads, and what it has read."""

    def __init__(self, text: str) -> None:
        """Start at the first character of TEXT."""
        self.text = text
        self.at = 0
        self.stack: list[str] = []
        # The current line up to here, with its quoted characters masked.
        self.line = ""
        self.current = Command("", "")
        self.commands: list[Command] = []
        # The here-documents that start after the current line.
        self.waiting: list[Body] = []

    def step(self) -> None:
        """Read the next part of the text."""
        text, i = self.text, self.at
        if text.startswith("\\\n", i) and self.stack[-1:] not in (["'"], ["$'"]):
            self.at += 2  # the shell joins the two lines
            return
        # In `$( )` a comment or here-document can hold a quote that opens nothing.
        code = not self.stack or self.stack[-1] == ")"
        if code and (self._comment() or self._heredoc() or self._line_end()):
            return
        if not self.stack and self._separator():
            return
        quoted = bool(self.stack)
        size = _quote_step(text, i, self.stack)
        plain = (code and text[i] != "\\") or text.startswith("$(", i)
        self.line += text[i : i + size] if plain else MASK * size
        masked = quoted or bool(self.stack) or size > 1
        self._add(text[i : i + size], masked=masked)

    def _add(self, piece: str, *, masked: bool) -> None:
        """Give the current statement PIECE, the next characters of the text."""
        self.current.text += piece
        self.current.flat += MASK * len(piece) if masked else piece
        self.at += len(piece)

    def _end_statement(self) -> None:
        """Close the current statement and start the next one."""
        self.commands.append(self.current)
        self.current = Command("", "")

    def _comment(self) -> bool:
        """Skip a comment."""
        before = self.current.text[-1:]
        if self.text[self.at] != "#" or (before and not before.isspace()):
            return False
        end = self.text.find("\n", self.at)
        self.at = len(self.text) if end < 0 else end
        return True

    def _heredoc(self) -> bool:
        """Read `<<WORD`; the text of one inside `$( )` belongs to no statement."""
        match = HEREDOC_RE.match(self.text, self.at)
        if not match or self.current.text.endswith("<") or _is_shift(self.line):
            return False
        dash, single, double, plain = match.groups()
        literal = plain is None or match.group(0)[-len(plain) - 1] == "\\"
        body = Body(single or double or plain, bool(dash), literal)
        self.waiting.append(body)
        if not self.stack:
            self.current.bodies.append(body)
        self.current.text += " "
        self.current.flat += MASK if self.stack else BODY_MARK
        self.at = match.end()
        return True

    def _line_end(self) -> bool:
        """Read a line end and the here-documents after it; `|` continues a pipeline."""
        if self.text[self.at] != "\n":
            return False
        self.line = ""
        self.at = _read_bodies(self.text, self.at + 1, self.waiting)
        self.waiting = []
        if self.stack or self.current.flat.rstrip().endswith(("|", "|&")):
            self.current.text += "\n"
            self.current.flat += MASK if self.stack else " "
        else:
            self._end_statement()
        return True

    def _separator(self) -> bool:
        """Read `;`, `&&`, `||` or `&`."""
        match = SEPARATOR_RE.match(self.text, self.at)
        if match is None:
            return False
        self.current.separator = match.group(0)
        self._end_statement()
        self.at = match.end()
        return True


def mark_background(commands: list[Command]) -> None:
    """Mark the statements that an `&` sends to the background: `a && b &` is two."""
    after = False
    for command in reversed(commands):
        joined = after and command.separator in ("&&", "||")
        command.background = after = joined or command.separator == "&"


def plain_blanks(text: str) -> str:
    """Replace each character that only Python takes for a blank or a line end.

    A mark and one character stand for each, and two marks for a mark in the text:
    different texts, which can be file names, stay different.
    """
    mark = chr(PLAIN_START)
    return TEXT_BLANK_RE.sub(
        lambda hit: mark + chr(PLAIN_START + ord(hit.group()) % PLAIN_START), text
    )


def raw_blanks(text: str) -> str:
    """Return the text that `plain_blanks` got."""
    return PLAIN_BLANK_RE.sub(
        lambda hit: chr(ord(hit.group(1)) % PLAIN_START or PLAIN_START), text
    )


def split_script(text: str) -> list[Command]:
    """Split shell text into statements, with here-document bodies attached.

    Pipelines stay in one statement. Comments are dropped.
    """
    text = plain_blanks(text)
    reader = Splitter(text)
    for _ in range(len(text) + 1):
        if reader.at >= len(text):
            break
        reader.step()
    commands = [
        item for item in [*reader.commands, reader.current] if item.text.strip()
    ]
    mark_background(commands)
    find_blocks(commands)
    return commands


def normal_word(word: str) -> str:
    """Return a shell word without its quotes and with `${X}` written as `$X`.

    A word with a single quote and a `$` stays as it is: it may name no variable.
    """
    if "'" in word and "$" in word:
        return word
    word = word.replace('"', "").replace("'", "")
    return re.sub(r"\$\{(\w+)\}", r"$\1", word)


def stage_parts(command: Command) -> list[Command]:
    """Split a statement at its unquoted pipes; each stage keeps its own bodies.

    A `case` pattern is no part of the first stage.
    """
    parts: list[Command] = []
    start, used = command.pattern_end, 0
    ends = [(m.start(), m.end()) for m in PIPE_RE.finditer(command.flat, start)]
    for end, after in [*ends, (len(command.flat), 0)]:
        flat = command.flat[start:end]
        bodies = command.bodies[used : used + flat.count(BODY_MARK)]
        text = command.text[start:end]
        parts.append(Command(text, flat, bodies=bodies, offset=start))
        used += len(bodies)
        start = after
    return parts


def command_text(stage: Command) -> str:
    """Return a stage from its command word on; "" for a bare assignment."""
    return split_assignments(stage)[1]


def split_assignments(stage: Command) -> tuple[list[str], str]:
    """Return the assignments at the start of a stage, and its text after them.

    `export a=1 b=2` holds nothing else, so the text is "".
    """
    found: list[str] = []
    rest = stage.text.strip()
    for _ in range(len(rest) + 1):
        match = WORD_OR_BRACE_RE.match(rest)
        if match is None:
            break
        word = match.group(0)
        if word in LEAD_WORDS:
            rest = rest[match.end() :].lstrip()
            continue
        if word in DECLARE_WORDS:
            return [*found, *split_arguments(rest)[1:]], ""
        if not ASSIGN_WORD_RE.match(word):
            break
        after = after_assignment(rest)
        found.append(rest[: len(rest) - len(after)].rstrip())
        rest = after
    return found, rest


def after_assignment(text: str) -> str:
    """Drop one leading `NAME=value` word, whose value may be quoted."""
    stack: list[str] = []
    i = 0
    for _ in range(len(text)):
        if i >= len(text) or (not stack and text[i].isspace()):
            break
        i += _quote_step(text, i, stack)
    return text[i:].lstrip()


def stdout_redirect(stage: Command) -> str | None:
    """Return the effective redirect of standard output, "" when it is unknown.

    The shell applies redirects from left to right, so the last one counts. One
    after a `)` belongs to the subshell and does not change those inside it.
    """
    files = [(m.start(), m.end()) for m in STDOUT_RE.finditer(stage.flat)]
    copies = [(m.start(), -1) for m in STDOUT_DUP_RE.finditer(stage.flat)]
    found = sorted(files + copies)
    if not found:
        return None
    closer = stage.flat.find(")", found[0][0])
    inner = [end for start, end in found if closer < 0 or start < closer]
    word = WORD_RE.match(stage.text, inner[-1]) if inner[-1] >= 0 else None
    return normal_word(word.group(0)) if word else ""


def without_redirects(stage: Command) -> str:
    """Return the text of a stage from its command word on, without redirects."""
    text = stage.text
    for match in reversed(list(REDIRECT_RE.finditer(stage.flat))):
        word = WORD_RE.match(text, match.end())
        text = text[: match.start()] + " " + text[word.end() if word else match.end() :]
    return command_text(Command(text, ""))


def stage_words(stage: Command) -> list[str]:
    """Return the command word of a stage and its arguments, without redirects."""
    return WORD_RE.findall(without_redirects(stage))


def command_word(stage: Command) -> str:
    """Return the command a stage runs, "" when there is none."""
    return "".join(stage_words(stage)[:1])


def file_arguments(stage: Command, program: str) -> list[str]:
    """Return the file arguments of a stage that runs PROGRAM, else nothing."""
    words = stage_words(stage)
    if words[:1] != [program]:
        return []
    return [normal_word(word) for word in words[1:] if not word.startswith("-")]


def stdout_targets(stage: Command) -> list[str]:
    """Return where a stage sends standard output: redirect target and tee files."""
    target = stdout_redirect(stage)
    return ([target] if target else []) + file_arguments(stage, "tee")


def sends_stdout_away(command: Command) -> bool:
    """True when the last stage of a statement redirects standard output.

    A last stage `tee FILE` still passes its text on.
    """
    return stdout_redirect(stage_parts(command)[-1]) is not None


def output_names(commands: list[Command]) -> set[str]:
    """Return the words that name the output file, aliases included."""
    names = {"$GITHUB_OUTPUT", "$env:GITHUB_OUTPUT"}
    for command in commands:
        alias = OUTPUT_ALIAS_RE.match(command.text)
        if alias:
            names.add("$" + alias.group(1))
    return names


def stays_at_command(word: str, at_command: bool) -> bool:
    """True when the word after WORD can still be a shell keyword."""
    if word in ("(", ")", "|"):
        return True
    known = word in LEAD_WORDS or word in BLOCK_OPENERS
    return at_command and (known or bool(ASSIGN_WORD_RE.match(word)))


def find_blocks(commands: list[Command]) -> list[Block]:
    """Return every closed block of a script, inner blocks before outer ones.

    A keyword counts only where a command can start. A `)` that closes no `(`
    ends a `case` pattern, which is recorded in its statement.
    """
    blocks: list[Block] = []
    stack: list[tuple[str, int, bool]] = []
    for index, command in enumerate(commands):
        at_command = True
        is_function = command.flat.split()[:1] == ["function"]
        for match in BLOCK_TOKEN_RE.finditer(command.flat):
            word = match.group(0)
            keyword = at_command or word in "()" or (is_function and word == "{")
            if keyword and stack and stack[-1][0] in BLOCK_OPENERS.get(word, ()):
                rest = slice(match.end(), None)
                tail = Command(command.text[rest], command.flat[rest])
                _, first, apart = stack.pop()
                apart = apart or command.background or len(stage_parts(tail)) > 1
                blocks.append(Block(first, index, tail, apart))
            elif keyword and word in OPENERS:
                piped = command.flat[: match.start()].rstrip(" \t\n&").endswith("|")
                stack.append((word, index, word == "(" or piped))
            elif word == ")" and stack and stack[-1][0] == "case":
                command.pattern_end = match.end()
            at_command = stays_at_command(word, at_command)
    return blocks


def block_diverted(block: Block) -> bool:
    """True when no text of a block leaves through the pipeline it starts."""
    stages = stage_parts(block.tail)
    if any(stdout_redirect(stage) is not None for stage in stages):
        return True
    return len(reaching_stages(block.tail)) < len(stages)


def block_reaches(block: Block, names: set[str]) -> bool:
    """True when the output of a whole block goes to one of the files NAMES."""
    return any(
        names & set(stdout_targets(stage))
        and len(reaching_stages(block.tail, i)) == i + 1
        for i, stage in enumerate(stage_parts(block.tail))
    )


def block_writers(
    commands: list[Command], block: Block, inner: list[Block]
) -> list[Writer]:
    """Return the statements whose text leaves through the end of BLOCK.

    INNER holds the blocks that close before it. One that sends its output
    elsewhere takes all its statements out.
    """
    diverted = {
        item.end: item.start
        for item in inner
        if item.start >= block.start and block_diverted(item)
    }
    found: list[Writer] = []
    at = block.end
    for _ in range(block.end - block.start + 1):
        if at < block.start:
            break
        if at in diverted:
            at = diverted[at]
        elif at < block.end and not sends_stdout_away(commands[at]):
            found.append(Writer(at, reaching_stages(commands[at])))
        at -= 1
    return found


def passes_input(stage: Command) -> bool:
    """True when a stage prints what it reads, and names no file to read instead."""
    word = command_word(stage)
    arguments = file_arguments(stage, word)
    names = [item for item in arguments if not COUNT_RE.fullmatch(item)]
    return word in PASSERS and len(names) <= PASSERS[word]


def copied_files(stage: Command) -> set[str]:
    """Return the files a stage prints: `< FILE`, and the arguments of cat."""
    files = set(file_arguments(stage, "cat"))
    if passes_input(stage):
        for match in STDIN_RE.finditer(stage.flat):
            word = WORD_RE.match(stage.text, match.end())
            if word:
                files.add(normal_word(word.group(0)))
    return files


def passes_pipe(stage: Command) -> bool:
    """True when a stage prints the text that the stage before it pipes in."""
    reads_other = "<" in stage.flat or BODY_MARK in stage.flat
    return passes_input(stage) and not reads_other


def reads_body(stage: Command) -> bool:
    """True when the last input redirect of a stage is a here-document."""
    return bool(stage.bodies) and stage.flat.rfind(BODY_MARK) > stage.flat.rfind("<")


def reaching_stages(command: Command, last: int | None = None) -> list[Command]:
    """Return stage `last` (default: the final one) and those that pipe into it."""
    stages = stage_parts(command)
    end = len(stages) - 1 if last is None else last
    cuts = [
        i
        for i in range(end)
        if stdout_redirect(stages[i]) is not None or not passes_pipe(stages[i + 1])
    ]
    return stages[max(cuts, default=-1) + 1 : end + 1]


def is_fixed(path: str, bindings: dict[str, list[str]]) -> bool:
    """True when a path does not depend on the directory the shell is in.

    A path that starts with a variable is fixed unless the script gives the
    variable a relative path: `$RUNNER_TEMP/f` and `f=$(mktemp)` are absolute.
    """
    variable = re.match(r"\$(\w+)", path)
    values = bindings.get(variable.group(1), []) if variable else [path]
    return all(value.startswith(("/", "~", "$", "`")) for value in values)


def from_here(path: str) -> str:
    """Return `t` for `$PWD/t`: both name the file in the current directory."""
    return re.sub(r"\A\$PWD(?:/+|\Z)", "./", path)


def path_bindings(commands: list[Command]) -> dict[str, list[str]]:
    """Collect every value that the script gives a variable, for `is_fixed`."""
    bindings: dict[str, list[str]] = {}
    for stage in [stage for command in commands for stage in stage_parts(command)]:
        for word in split_assignments(stage)[0]:
            name, _, value = normal_word(word).partition("=")
            bindings.setdefault(name, []).append(value)
    return bindings


def tidy_path(path: str, *, links: bool = False) -> str:
    """Remove `.` and `..` from a path, but no `..` directly after a variable.

    With LINKS any folder can be a symbolic link, and `link/..` is not the folder
    that holds the link: then `..` stays.
    """
    if links:
        kept = [part for part in path.split("/")[1:] if part not in ("", ".")]
        first = path.partition("/")[0]
        return "/".join([*([] if first == "." else [first]), *kept])
    if not path.startswith(("$", "~", "`")):
        return posixpath.normpath(path)
    head, _, rest = path.partition("/")
    return f"{head}/{posixpath.normpath(rest)}" if rest else head


def makes_links(commands: list[Command]) -> bool:
    """True when a statement holds the word `ln`, whatever program it runs."""
    return any(LINK_RE.search(command.flat) for command in commands)


def sets_physical(commands: list[Command]) -> bool:
    """True when a statement makes `cd` leave the target of a link, as `set -P` does."""
    for stage in [stage for command in commands for stage in stage_parts(command)]:
        words = [normal_word(word) for word in stage_words(stage)]
        setter = next((word for word in words if word in {"set", "shopt"}), "")
        options = words[words.index(setter) + 1 :] if setter else []
        if "physical" in options or any(map(PHYSICAL_RE.fullmatch, options)):
            return True
    return False


def next_folders(
    stage: Command,
    stack: list[str],
    index: int,
    bindings: dict[str, list[str]],
    *,
    physical: bool = False,
) -> list[str]:
    """Return the directory stack after one stage of statement INDEX.

    The last entry is the current directory. For `cd ..` the shell takes the last
    name off that directory, also when the name is a symbolic link; not with `-P`,
    nor when the script is PHYSICAL. Which mode a `cd` runs in is not worked out: in
    such a script the directory after `name/..` is not known.
    """
    word, *arguments = stage_words(stage) or [""]
    if word not in ("cd", "pushd", "popd"):
        return stack
    if word == "popd" and len(stack) > 1 and not arguments:
        return stack[:-1]
    path = from_here(normal_word(arguments[-1])) if arguments else ""
    follows = any(map(PHYSICAL_RE.fullmatch, arguments))
    full = path if is_fixed(path, bindings) else posixpath.join(stack[-1], path)
    follows = follows or (physical and NAME_PARENT_RE.search(full) is not None)
    if path.startswith(("-", "+")) or not path or follows:
        folder = f"$ {index}"  # Not known: a name that no script can use.
    else:
        folder = tidy_path(full, links=physical)
    return [*(stack if word == "pushd" else stack[:-1]), folder]


def moves_shell(command: Command, stages: list[Command]) -> bool:
    """True when a `cd` in the last of STAGES changes the directory of what follows.

    A pipeline and a background job run in subshells. In `a | { cd b` what follows
    is inside the same block.
    """
    if command.background:
        return False
    first = BLOCK_TOKEN_RE.match(stages[-1].flat.lstrip())
    return len(stages) == 1 or (first is not None and first.group(0) in OPENERS)


class Folders:
    """The directory that each statement of a script runs in."""

    def __init__(self, commands: list[Command]) -> None:
        """Follow `cd`, `pushd` and `popd`; a subshell ends where it began.

        "" is the directory of the step.
        """
        self.bindings = path_bindings(commands)
        physical = sets_physical(commands)
        self.links = physical or makes_links(commands)
        self.stacks: list[list[str]] = []
        # For each statement: where a subshell ends in it, and its first statement.
        self.ends: dict[int, list[tuple[int, int]]] = {}
        for block in find_blocks(commands):
            if block.subshell:
                at = len(commands[block.end].flat) - len(block.tail.flat)
                self.ends.setdefault(block.end, []).append((at, block.start))
        stack = [""]
        for index, command in enumerate(commands):
            self.stacks.append(stack)
            if index in self.ends:
                stack = self.stacks[self.ends[index][-1][1]]
            else:
                stages = stage_parts(command)
                if moves_shell(command, stages):
                    stack = next_folders(
                        stages[-1], stack, index, self.bindings, physical=physical
                    )

    def full(self, path: str, index: int, offset: int = 0) -> str:
        """Return the file that PATH names at character OFFSET of statement INDEX."""
        path = from_here(path)
        # A name written before `..` can be a link that was there before the script.
        links = self.links or NAME_PARENT_RE.search(path) is not None
        if is_fixed(path, self.bindings):
            return tidy_path(path, links=links)
        ended = [start for at, start in self.ends.get(index, []) if at <= offset]
        folder = self.stacks[(ended or [index])[-1]][-1]
        return tidy_path(posixpath.join(folder, path), links=links)

    def written(self, stage: Command, index: int) -> set[str]:
        """Return the files that a stage of statement INDEX sends its output to."""
        files = {
            self.full(path, index, stage.offset)
            for path in file_arguments(stage, "tee")
        }
        redirect = STDOUT_RE.search(stage.flat)
        target = stdout_redirect(stage)
        if redirect and target:
            files.add(self.full(target, index, stage.offset + redirect.start()))
        return files


def writers_to(commands: list[Command], limits: dict[str, int]) -> list[Writer]:
    """Return the writers of each file in limits above its statement number."""
    folders = Folders(commands)
    found: list[Writer] = []
    for index, command in enumerate(commands):
        names = {name for name, limit in limits.items() if index < limit}
        reach = [
            i
            for i, stage in enumerate(stage_parts(command))
            if names & folders.written(stage, index)
        ]
        found.extend(Writer(index, reaching_stages(command, i)) for i in reach)
    blocks = find_blocks(commands)
    for position, block in enumerate(blocks):
        names = {name for name, limit in limits.items() if block.end < limit}
        # A redirect of a block opens its file before the block can run `cd`.
        targets = {
            path
            for stage in stage_parts(block.tail)
            for path in stdout_targets(stage)
            if folders.full(path, block.start) in names
        }
        if targets and block_reaches(block, targets):
            found.extend(block_writers(commands, block, blocks[:position]))
    return found


def output_writers(commands: list[Command]) -> list[Writer]:
    """Return every statement whose text reaches GITHUB_OUTPUT, copies included."""
    names = output_names(commands)
    folders = Folders(commands)
    found = writers_to(commands, dict.fromkeys(names, len(commands)))
    copied: dict[str, int] = {}
    for writer in found:
        for stage in writer.stages:
            for path in copied_files(stage) - names:
                name = folders.full(path, writer.index, stage.offset)
                copied[name] = max(copied.get(name, 0), writer.index)
    return found + writers_to(commands, copied)


def literal_bindings(commands: list[Command]) -> dict[str, list[str]]:
    """Collect `NAME=literal` shell variables, each with its values."""
    bindings: dict[str, list[str]] = {}
    for stage in [stage for command in commands for stage in stage_parts(command)]:
        for word in split_assignments(stage)[0]:
            match = LITERAL_ASSIGN_RE.fullmatch(normal_word(word))
            if match:
                bindings.setdefault(match.group(1), []).append(match.group(2))
    return bindings


@dataclass(frozen=True)
class ShellStart:
    """What the arguments of a shell say: its script, `-c`, and the mode of `cd`."""

    script: str
    command: bool
    physical: bool


def after_long_options(words: list[str]) -> list[str]:
    """Return the arguments of a shell behind its long options."""
    at = 0
    for _ in words:
        word = words[at] if at < len(words) else ""
        name = word.lstrip("-")
        if word == name or name not in SHELL_LONG_OPTIONS:
            break
        at += 2 if name in SHELL_FILE_OPTIONS else 1
    return words[at:]


def shell_start(words: list[str]) -> ShellStart:
    """Read the arguments of a shell as bash does: of `-P` and `+P` the last counts.

    The script is "" when the shell reads its input, and never "" with `-c`.
    """
    rest = after_long_options(words)
    script = letters = ""
    physical = False
    values: list[str] = []  # The sign of each `o` or `O` whose value comes next.
    for at, word in enumerate(rest):
        if values:
            if word == "physical":
                physical = values[0] == "-"
            values = values[1:]
        elif word in ("-", "--"):
            script = "".join(rest[at + 1 : at + 2])
            break
        elif SHELL_OPTIONS_RE.fullmatch(word):
            letters += word[1:]
            physical = word[0] == "-" if "P" in word else physical
            values = [word[0] for letter in word if letter in "oO"]
        elif not word.startswith("-"):
            script = word
            break
    if "c" in letters:
        script = script or "-c"
    elif "s" in letters:
        script = ""
    return ShellStart(script, "c" in letters, physical)


def starts_physical(text: str) -> bool:
    """True when the shell that TEXT starts is in the mode of `set -P`.

    With `-c` a shell in the command counts as well, as in `sh -c "bash -P x"`.
    """
    words = re.sub(r"[\"'\\]", "", text).split()
    for at, word in enumerate(words):
        if SHELL_RE.fullmatch(word):
            start = shell_start(words[at + 1 :])
            if start.physical or not start.command:
                return start.physical
    return False


def run_target(stage: Command) -> tuple[str, str]:
    """Return `(interpreter, script)` of a stage; empty strings when absent."""
    words = [normal_word(word) for word in stage_words(stage)]
    if not words:
        return "", ""
    if not INTERPRETER_RE.fullmatch(words[0]):
        return "", words[0]
    if not PYTHON_RE.fullmatch(words[0]):
        return words[0], shell_start(words[1:]).script
    for word in words[1:]:
        if word == "-":
            break
        if not word.startswith("-"):
            return words[0], word
    return words[0], ""


def split_arguments(text: str) -> list[str]:
    """Split the arguments of a command at the blanks outside quotes."""
    words: list[str] = []
    rest = text.lstrip()
    for _ in range(len(text)):
        if not rest:
            break
        after = after_assignment(rest)
        words.append(rest[: len(rest) - len(after)].rstrip())
        rest = after
    return words


def printed_word(text: str) -> str:
    """Mask each backslash of a text that is printed with its backslashes as they are."""
    return text if ESCAPES_RE.search(text) else text.replace("\\", MASK)


def field_lines(layout: str, arguments: list[str]) -> list[str]:
    """Return the arguments of `printf` that start a line, each with its `=` or `<<`.

    `printf` repeats its format until every argument is used.
    """
    layout = re.sub(r"^\$?[\"']|[\"']$", "", layout)
    fields = [m for m in FIELD_RE.finditer(layout) if m.group(1) != "%"]
    lines: list[str] = []
    for i, word in enumerate(arguments if fields else []):
        at = fields[i % len(fields)]
        before = layout[: at.start()] or (layout if i >= len(fields) else "\n")
        if at.group(1) not in ("s", "b") or not before.endswith(("\\n", "\n")):
            continue
        if at.group(2):
            lines.append(normal_word(word) + at.group(2))
        else:
            lines.append(printed_word(word) if at.group(1) == "s" else word)
    return lines


def hide_literal_dollars(text: str) -> str:
    """Mask each `$` inside single quotes: the shell puts no value there."""
    stack: list[str] = []
    found = ""
    i = 0
    for _ in range(len(text)):
        if i >= len(text):
            break
        size = _quote_step(text, i, stack)
        piece = text[i : i + size]
        opens = piece == "$'"
        hidden = stack[-1:] in (["'"], ["$'"]) and not opens
        found += piece.replace("$", MASK) if hidden else piece
        i += size
    return found


def prints_key(stage: Command, name: str, bindings: dict[str, list[str]]) -> bool:
    """True when the arguments of `echo` or `printf` start a line with the key NAME.

    An argument of `printf` after the format counts only when its `%s` starts a
    line. Bash prints the `\\n` of a plain `echo` as it is.
    """
    word = command_word(stage)
    if word not in PRINTERS:
        return False
    shown = hide_literal_dollars(without_redirects(stage)[len(word) :])
    if word == "echo":
        lines = [shown if ECHO_ESCAPES_RE.match(shown) else printed_word(shown)]
    else:
        shown = re.sub(r"^\s*--\s", "", shown)
        layout, *arguments = split_arguments(shown) or [""]
        lines = [layout, *field_lines(layout, arguments)]
    return any(has_key(line, name, PRINT_START, bindings) for line in lines)


def commands_write(
    writers: list[Writer],
    bindings: dict[str, list[str]],
    name: str,
) -> bool:
    """True when the text of one writer holds the key NAME."""
    for stage in [stage for writer in writers for stage in writer.stages]:
        if prints_key(stage, name, bindings):
            return True
        if reads_body(stage) and passes_input(stage):
            body = stage.bodies[-1]
            text = body.text.replace("$", MASK) if body.literal else body.text
            if has_key(text, name, LINE_START, bindings):
                return True
    return False


def with_mode(source: str, *, physical: bool) -> str:
    """Return a shell text with `set -P` in front when its shell starts PHYSICAL."""
    return f"set -P\n{source}" if physical else source


def stage_physical(stage: Command, place: Place) -> bool:
    """True when the shell that a stage starts is in the mode of `set -P`."""
    named = MODE_VARIABLE in stage.text
    return place.physical or named or starts_physical(" ".join(stage_words(stage)))


def shell_script_writes(source: str, name: str, *, redirected: bool) -> bool:
    """True when a shell script writes the key NAME; its own calls are not followed."""
    commands = split_script(source)
    writers = output_writers(commands)
    if redirected:
        writers += [
            Writer(at, reaching_stages(item))
            for at, item in enumerate(commands)
            if not sends_stdout_away(item)
        ]
    return commands_write(writers, literal_bindings(commands), name)


def script_writes(stage: Command, name: str, place: Place, *, redirected: bool) -> bool:
    """True when a stage runs a repository script that writes the key NAME."""
    runner, script = run_target(stage)
    if place.directory is None or not REPO_SCRIPT_RE.fullmatch(script):
        return False
    root = place.root.resolve()
    path = (root / place.directory / script).resolve()
    if not path.is_relative_to(root):
        return False
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if path.suffix == ".py":
        return python_writes(source, name, redirected=redirected)
    # Its first line sets options only when no shell is named in front of it.
    first = source.partition("\n")[0]
    own = not runner and first.startswith("#!") and starts_physical(first)
    source = with_mode(source, physical=own or stage_physical(stage, place))
    return shell_script_writes(source, name, redirected=redirected)


def body_writes(
    stages: list[Command], name: str, place: Place, *, redirected: bool
) -> bool:
    """True when a here-document that one of STAGES runs writes the key NAME."""
    for stage in stages:
        runner, script = run_target(stage)
        if script or not reads_body(stage) or not INTERPRETER_RE.fullmatch(runner):
            continue
        text = raw_blanks(stage.bodies[-1].text)
        if PYTHON_RE.fullmatch(runner):
            writes = python_writes(text, name, redirected=redirected)
        else:
            text = with_mode(text, physical=stage_physical(stage, place))
            writes = shell_script_writes(text, name, redirected=redirected)
        if writes:
            return True
    return False


def first_move(commands: list[Command]) -> int:
    """Return the number of the first statement that changes the directory."""
    for index, command in enumerate(commands):
        if any(command_word(s) in ("cd", "pushd") for s in stage_parts(command)):
            return index
    return len(commands)


def scripts_not_read(run_text: str, place: Place) -> list[str]:
    """Return the repository scripts of a step that run in an unknown directory."""
    commands = split_script(run_text)
    known = 0 if place.directory is None else first_move(commands)
    scripts = [
        run_target(stage)[1]
        for command in commands[known:]
        for stage in stage_parts(command)
    ]
    return [script for script in scripts if REPO_SCRIPT_RE.fullmatch(script)]


def step_writes_output(run_text: str, name: str, place: Place) -> bool:
    """True when the `run:` text of a step that starts in PLACE writes the output NAME."""
    commands = split_script(run_text)
    writers = output_writers(commands)
    if commands_write(writers, literal_bindings(commands), name):
        return True
    known = first_move(commands)
    moved = replace(place, directory=None)
    everything = [Writer(i, stage_parts(item)) for i, item in enumerate(commands)]
    runs = [(writer, True) for writer in writers]
    runs += [(writer, False) for writer in everything]
    for writer, redirected in runs:
        here = place if writer.index < known else moved
        if body_writes(writer.stages, name, here, redirected=redirected) or any(
            script_writes(stage, name, here, redirected=redirected)
            for stage in writer.stages
        ):
            return True
    return False
