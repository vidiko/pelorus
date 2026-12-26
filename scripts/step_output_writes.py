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

Text sent elsewhere (another file, `$GITHUB_ENV`, standard output or error), a
shell variable, a comment, an argument of a command that prints nothing and a
Python keyword argument are no writes. The last redirect of standard output
counts, and in nested blocks the innermost one. A copied file counts with what
was written above the copy. Output names ignore case, as the runner does.

This reads text, it does not run it: a write that can never execute still
counts, a file that is overwritten before the copy still counts, and a form
not listed above is reported as missing.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import pathlib
import re

HEREDOC_RE = re.compile(r"<<(?!<)(-?)[ \t]*(?:'([\w.-]+)'|\"([\w.-]+)\"|\\?([\w.-]+))")
SEPARATOR_RE = re.compile(r";;|;|&&|\|\||(?<![<>&|])&(?![>&])")
# `1>` is standard output, and so is `v=1>`: only a separate number is a descriptor.
STDOUT_RE = re.compile(
    r"(?:&|(?:(?<=\s)|^)1|[^\s\d;|&()<>]\d+|(?<![0-9&<>]))>>?(?![>&(])\|?[ \t]*"
)
STDOUT_DUP_RE = re.compile(r"(?:(?:(?<=\s)|^)1|(?<![0-9&<>]))>&")
STDIN_RE = re.compile(r"(?<![0-9<])<(?![<&(])[ \t]*")
REDIRECT_RE = re.compile(r"(?:&|(?:(?<=\s)|^)\d+)?[<>]+[&|]?[ \t]*")
WORD_RE = re.compile(r"\"[^\"]*\"|'[^']*'|[^\s;|&<>()]+")
WORD_OR_BRACE_RE = re.compile(r"\(|" + WORD_RE.pattern)
PIPE_RE = re.compile(r"(?<!>)\|&?")
ASSIGN_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
OUTPUT_ALIAS_RE = re.compile(
    r"^\s*(?:(?:export|local|readonly|declare)\s+)?([A-Za-z_]\w*)="
    r"[\"']?\$\{?GITHUB_OUTPUT\}?[\"']?\s*$"
)
LITERAL_ASSIGN_RE = re.compile(r"\b([A-Za-z_]\w*)=([A-Za-z0-9_.-]+)\b")
PRINTF_KEY_RE = re.compile(
    r"\bprintf\s+(?:--\s+)?[\"']%s(=|<<)[^\"']*[\"']\s+(\"[^\"]+\"|'[^']+'|\S+)"
)
INTERPRETER_RE = re.compile(r"(?:.*/)?(?:python(?:3(?:\.\d+)?)?|bash|sh)")
PYTHON_RE = re.compile(r"(?:.*/)?python(?:3(?:\.\d+)?)?")
REPO_SCRIPT_RE = re.compile(
    r"(?:\./)?((?:scripts|tools|ffmpeg-patches)/[A-Za-z0-9_./-]+\.(?:py|sh|bash))"
)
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
# Commands that print none of their arguments.
SILENT_COMMANDS = frozenset(": true false [ [[ test let read".split())
# The start of a word in command text, and the start of a line.
WORD_START = r"(?:^|[\s\"']|\\n)"
LINE_START = r"^[ \t]*"
KEY_END = r"(?:=|<<(?!<))"
KEY_TEMPLATE = r"((?:[\w.-]|\$\{\w+\}|\$(?=\w))+)"
KEY_TOKEN_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)|([\w.-]+)")
FILE_WRITERS = frozenset({"write", "writelines", "write_text"})
OPEN_MODE_RE = re.compile(r"[rwaxbt+]+")
LOG_CALLS = frozenset("debug info warning error critical exception log".split())
MASK = "\0"


@dataclass
class Command:
    """One shell statement: raw text, same-length text with quotes masked, bodies."""

    text: str
    flat: str
    heredocs: list[tuple[str, bool]] = field(default_factory=list)
    body: str = ""


@dataclass
class Writer:
    """A statement, its place in the script, and the stages that reach a file."""

    index: int
    command: Command
    stages: list[Command]


@dataclass
class Block:
    """A block: its first and last statement, and the text after its closing word."""

    start: int
    end: int
    tail: Command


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


def _read_bodies(text: str, i: int, owners: list[Command]) -> int:
    """Read the here-document bodies that start at text[i]; return the next index."""
    for command in owners:
        for word, dashed in command.heredocs:
            lines: list[str] = []
            for _ in range(text.count("\n", i) + 1):
                if i >= len(text):
                    break
                end = text.find("\n", i)
                end = len(text) if end < 0 else end
                line = text[i:end]
                i = end + 1
                if (line.lstrip("\t") if dashed else line).rstrip() == word:
                    break
                lines.append(line)
            command.body += "\n".join(lines) + "\n"
    return i


def split_script(text: str) -> list[Command]:
    """Split shell text into statements, with here-document bodies attached.

    Pipelines stay in one statement. Comments are dropped.
    """
    text = text.replace("\\\n", "  ")
    commands: list[Command] = []
    current = Command("", "")
    line_start = 0
    stack: list[str] = []
    i = 0
    for _ in range(len(text) + 1):
        if i >= len(text):
            break
        if not stack:
            separator = SEPARATOR_RE.match(text, i)
            heredoc = HEREDOC_RE.match(text, i)
            if text[i] == "\n" or separator:
                commands.append(current)
                current = Command("", "")
                i = separator.end() if separator else i + 1
                if separator is None:
                    i = _read_bodies(text, i, commands[line_start:])
                    line_start = len(commands)
                continue
            if text[i] == "#" and (not current.text or current.text[-1].isspace()):
                end = text.find("\n", i)
                i = len(text) if end < 0 else end
                continue
            if heredoc and not current.text.endswith("<"):
                word = heredoc.group(2) or heredoc.group(3) or heredoc.group(4)
                current.heredocs.append((word, bool(heredoc.group(1))))
                current.text += " "
                current.flat += " "
                i = heredoc.end()
                continue
        quoted = bool(stack)
        size = _quote_step(text, i, stack)
        piece = text[i : i + size]
        masked = quoted or bool(stack) or size > 1
        current.text += piece
        current.flat += MASK * len(piece) if masked else piece
        i += size
    commands.append(current)
    return [item for item in commands if item.text.strip()]


def normal_word(word: str) -> str:
    """Return a shell word without its quotes and with `${X}` written as `$X`.

    A single-quoted word with a `$` keeps its quotes: it names no variable.
    """
    if word.startswith("'") and "$" in word:
        return word
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "'\"":
        word = word[1:-1]
    return re.sub(r"\$\{(\w+)\}", r"$\1", word)


def stage_parts(command: Command) -> list[Command]:
    """Split a statement at its unquoted pipes."""
    parts: list[Command] = []
    start = 0
    for match in PIPE_RE.finditer(command.flat):
        parts.append(
            Command(
                command.text[start : match.start()], command.flat[start : match.start()]
            )
        )
        start = match.end()
    parts.append(Command(command.text[start:], command.flat[start:]))
    return parts


def command_text(stage: Command) -> str:
    """Return a stage from its command word on; "" for a bare assignment."""
    rest = stage.text.strip()
    for _ in range(len(rest) + 1):
        match = WORD_OR_BRACE_RE.match(rest)
        if match is None:
            break
        word = match.group(0)
        if word in LEAD_WORDS:
            rest = rest[match.end() :].lstrip()
            continue
        if not ASSIGN_WORD_RE.match(word):
            return "" if word in DECLARE_WORDS else rest
        rest = after_assignment(rest)
    return rest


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


def file_arguments(stage: Command, program: str) -> list[str]:
    """Return the file arguments of a stage that runs PROGRAM, else nothing.

    Redirect targets are left out.
    """
    text = stage.text
    for match in reversed(list(REDIRECT_RE.finditer(stage.flat))):
        word = WORD_RE.match(text, match.end())
        text = text[: match.start()] + " " + text[word.end() if word else match.end() :]
    words = WORD_RE.findall(command_text(Command(text, "")))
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
    ends a `case` pattern.
    """
    blocks: list[Block] = []
    stack: list[tuple[str, int]] = []
    for index, command in enumerate(commands):
        at_command = True
        is_function = command.flat.split()[:1] == ["function"]
        for match in BLOCK_TOKEN_RE.finditer(command.flat):
            word = match.group(0)
            keyword = at_command or word in "()" or (is_function and word == "{")
            if keyword and stack and stack[-1][0] in BLOCK_OPENERS.get(word, ()):
                rest = slice(match.end(), None)
                tail = Command(command.text[rest], command.flat[rest])
                blocks.append(Block(stack.pop()[1], index, tail))
            elif keyword and word in OPENERS:
                stack.append((word, index))
            at_command = stays_at_command(word, at_command)
    return blocks


def block_diverted(block: Block) -> bool:
    """True when no text of a block leaves through the pipeline it starts."""
    stages = stage_parts(block.tail)
    return any(stdout_redirect(stage) is not None for stage in stages)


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
            found.append(Writer(at, commands[at], reaching_stages(commands[at])))
        at -= 1
    return found


def copied_files(stage: Command) -> set[str]:
    """Return the files a stage reads: `< FILE` and the arguments of cat."""
    files: set[str] = set()
    for match in STDIN_RE.finditer(stage.flat):
        word = WORD_RE.match(stage.text, match.end())
        if word:
            files.add(normal_word(word.group(0)))
    return files.union(file_arguments(stage, "cat"))


def reaching_stages(command: Command, last: int | None = None) -> list[Command]:
    """Return stage `last` (default: the final one) and those that pipe into it."""
    stages = stage_parts(command)
    end = len(stages) - 1 if last is None else last
    cuts = [i for i in range(end) if stdout_redirect(stages[i]) is not None]
    return stages[max(cuts, default=-1) + 1 : end + 1]


def writers_to(commands: list[Command], limits: dict[str, int]) -> list[Writer]:
    """Return the writers of each file in limits above its statement number."""
    found: list[Writer] = []
    for index, command in enumerate(commands):
        names = {name for name, limit in limits.items() if index < limit}
        reach = [
            i
            for i, stage in enumerate(stage_parts(command))
            if names & set(stdout_targets(stage))
        ]
        found.extend(Writer(index, command, reaching_stages(command, i)) for i in reach)
    blocks = find_blocks(commands)
    for position, block in enumerate(blocks):
        names = {name for name, limit in limits.items() if block.end < limit}
        if names and block_reaches(block, names):
            found.extend(block_writers(commands, block, blocks[:position]))
    return found


def output_writers(commands: list[Command]) -> list[Writer]:
    """Return every statement whose text reaches GITHUB_OUTPUT, copies included."""
    names = output_names(commands)
    found = writers_to(commands, dict.fromkeys(names, len(commands)))
    copied: dict[str, int] = {}
    for writer in found:
        for stage in writer.stages:
            for name in copied_files(stage) - names:
                copied[name] = max(copied.get(name, 0), writer.index)
    return found + writers_to(commands, copied)


def hide_quoted_blanks(text: str) -> str:
    """Mask blanks inside quotes, so that no word inside a value looks like a key."""
    out: list[str] = []
    stack: list[str] = []
    i = 0
    for _ in range(len(text)):
        if i >= len(text):
            break
        in_quotes = bool(stack) and stack[-1] in ("'", '"', "$'")
        size = _quote_step(text, i, stack)
        piece = text[i : i + size]
        out.append(MASK if in_quotes and piece in (" ", "\t") else piece)
        i += size
    return "".join(out)


def key_matches(template: str, name: str, bindings: dict[str, list[str]]) -> bool:
    """True when a key such as `${a}_$b` can spell NAME with the known values.

    It tracks the lengths of NAME that are spelled so far and builds no list of
    combinations. Each use of a variable is read on its own.
    """
    lengths = {0}
    for braced, plain, literal in KEY_TOKEN_RE.findall(template):
        values = [literal] if literal else bindings.get(braced or plain, [])
        lengths = {
            at + len(value)
            for at in lengths
            for value in values
            if name.lower().startswith(value.lower(), at)
        }
    return len(name) in lengths


def has_key(
    text: str, name: str, start: str, bindings: dict[str, list[str]] | None = None
) -> bool:
    """True when text holds `NAME=` or `NAME<<` after the pattern start."""
    if re.search(start + re.escape(name) + KEY_END, text, re.M):
        return True
    return any(
        key_matches(template, name, bindings or {})
        for template in re.findall(start + KEY_TEMPLATE + KEY_END, text, re.M)
    )


def literal_bindings(commands: list[Command]) -> dict[str, list[str]]:
    """Collect `NAME=literal` shell variables, each with its distinct values."""
    bindings: dict[str, list[str]] = {}
    for command in commands:
        for name, value in LITERAL_ASSIGN_RE.findall(command.text):
            values = bindings.setdefault(name, [])
            if value not in values:
                values.append(value)
    return bindings


def run_target(stage: Command) -> tuple[str, str]:
    """Return `(interpreter, script)` of a stage; empty strings when absent."""
    words = [normal_word(word) for word in WORD_RE.findall(command_text(stage))]
    if not words:
        return "", ""
    if not INTERPRETER_RE.fullmatch(words[0]):
        return "", words[0]
    script = next((word for word in words[1:] if not word.startswith("-")), "")
    return words[0], script


def runs_interpreter(command: Command) -> bool:
    """True when a here-document of this statement is code, not output text."""
    return any(
        INTERPRETER_RE.fullmatch(run_target(stage)[0]) for stage in stage_parts(command)
    )


def prints_nothing(stage: Command) -> bool:
    """True when the command of a stage never prints its arguments."""
    return command_text(stage).split()[:1] in [[name] for name in SILENT_COMMANDS]


def commands_write(
    writers: list[Writer],
    bindings: dict[str, list[str]],
    name: str,
) -> bool:
    """True when the text of one writer holds the key NAME."""
    for writer in writers:
        printing = [stage for stage in writer.stages if not prints_nothing(stage)]
        body = "" if runs_interpreter(writer.command) else writer.command.body
        if not printing:
            continue
        if has_key(body, name, LINE_START, bindings):
            return True
        for stage in printing:
            text = command_text(stage)
            keys = [normal_word(arg) + sep for sep, arg in PRINTF_KEY_RE.findall(text)]
            shown = "\n".join([hide_quoted_blanks(text), *keys])
            if has_key(shown, name, WORD_START, bindings):
                return True
    return False


def call_name(node: ast.AST) -> str:
    """Return the last name of a called function: `write` for `f.write()`."""
    if not isinstance(node, ast.Call):
        return ""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def standard_stream(node: ast.Call) -> str:
    """Return "stderr" or "stdout" when a call writes there, "" when it does not."""
    if call_name(node) in LOG_CALLS:
        return "stderr"
    targets = [k.value for k in node.keywords if k.arg == "file"]
    if isinstance(node.func, ast.Attribute):
        targets.append(node.func.value)
    elif call_name(node) == "print" and not targets:
        return "stdout"
    for target in targets:
        name = getattr(target, "attr", getattr(target, "id", ""))
        if name in ("stderr", "stdout"):
            return name
    return ""


def writes_file(node: ast.AST) -> bool:
    """True for a call that writes a file, or opens one in a mode that can write."""
    if not isinstance(node, ast.Call) or standard_stream(node):
        return False
    if call_name(node) != "open":
        return call_name(node) in FILE_WRITERS
    values = [*node.args, *(k.value for k in node.keywords if k.arg == "mode")]
    texts = [str(v.value) for v in values if isinstance(v, ast.Constant)]
    return any(OPEN_MODE_RE.fullmatch(t) and set(t) & set("wax+") for t in texts)


def opens_output_file(tree: ast.Module) -> bool:
    """True when source looks GITHUB_OUTPUT up as a variable and writes a file."""
    looked_up: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript):
            looked_up.append(node.slice)
        elif isinstance(node, ast.Call) and call_name(node) in ("get", "getenv"):
            looked_up.extend(node.args[:1])
    return any(
        isinstance(key, ast.Constant) and key.value == "GITHUB_OUTPUT"
        for key in looked_up
    ) and any(writes_file(node) for node in ast.walk(tree))


def written_nodes(tree: ast.Module, *, redirected: bool) -> list[ast.AST]:
    """Return the nodes whose text can be written.

    Docstrings, log calls and text for standard error never are. Text for
    standard output counts only when that is redirected.
    """
    unread = ("stderr",) if redirected else ("stderr", "stdout")
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skipped.add(id(node.value))
        elif isinstance(node, ast.Call) and standard_stream(node) in unread:
            skipped.update(id(item) for item in ast.walk(node))
    return [node for node in ast.walk(tree) if id(node) not in skipped]


def is_pair(node: ast.AST) -> bool:
    """True for an f-string that starts `{key}=` or `{key}<<`."""
    return (
        isinstance(node, ast.JoinedStr)
        and len(node.values) > 1
        and isinstance(node.values[0], ast.FormattedValue)
        and isinstance(node.values[1], ast.Constant)
        and str(node.values[1].value).startswith(("=", "<<"))
    )


def python_writes(source: str, name: str, *, redirected: bool) -> bool:
    """True when Python source prints or writes the key NAME.

    Without a redirect the source must open the file GITHUB_OUTPUT itself.
    With `f"{key}={value}"` in the source, a string that is exactly NAME counts.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    if not redirected and not opens_output_file(tree):
        return False
    nodes = written_nodes(tree, redirected=redirected)
    strings = [
        node.value
        for node in nodes
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    if name.lower() in map(str.lower, strings) and any(map(is_pair, nodes)):
        return True
    return any(has_key(text, name, LINE_START) for text in strings)


def shell_script_writes(source: str, name: str, *, redirected: bool) -> bool:
    """True when a shell script writes the key NAME; its own calls are not followed."""
    commands = split_script(source)
    writers = output_writers(commands)
    if redirected:
        writers += [
            Writer(at, item, reaching_stages(item))
            for at, item in enumerate(commands)
            if not sends_stdout_away(item)
        ]
    return commands_write(writers, literal_bindings(commands), name)


def script_writes(
    stage: Command, name: str, repo_root: pathlib.Path, *, redirected: bool
) -> bool:
    """True when a stage runs a repository script that writes the key NAME."""
    match = REPO_SCRIPT_RE.fullmatch(run_target(stage)[1])
    if match is None:
        return False
    path = repo_root / match.group(1)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    check = python_writes if path.suffix == ".py" else shell_script_writes
    return check(source, name, redirected=redirected)


def body_writes(command: Command, name: str, *, redirected: bool) -> bool:
    """True when a here-document fed to an interpreter writes the key NAME."""
    if not command.body:
        return False
    runners = [run_target(stage)[0] for stage in stage_parts(command)]
    if any(PYTHON_RE.fullmatch(runner) for runner in runners):
        return python_writes(command.body, name, redirected=redirected)
    return runs_interpreter(command) and shell_script_writes(
        command.body, name, redirected=redirected
    )


def step_writes_output(run_text: str, name: str, repo_root: pathlib.Path) -> bool:
    """True when the `run:` text of a step writes the output NAME."""
    commands = split_script(run_text)
    writers = output_writers(commands)
    if commands_write(writers, literal_bindings(commands), name):
        return True
    for writer in writers:
        if body_writes(writer.command, name, redirected=True):
            return True
        if any(
            script_writes(stage, name, repo_root, redirected=True)
            for stage in writer.stages
        ):
            return True
    return any(
        body_writes(command, name, redirected=False)
        or any(
            script_writes(stage, name, repo_root, redirected=False)
            for stage in stage_parts(command)
        )
        for command in commands
    )
