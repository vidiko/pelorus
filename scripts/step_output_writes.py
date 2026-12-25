# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Decide whether the shell text of a workflow step writes a named step output.

Used by scripts/check-step-outputs.py. A write is `NAME=` or `NAME<<` in text
that reaches the file `$GITHUB_OUTPUT`:

- a command or pipeline redirected to it, or piped into `tee`;
- a here-document, or a `{ }`, loop, `if` or `case` block, redirected to it;
- a file that the step wrote before and then copies into it;
- a repository script that is run (not only named) and either opens
  `GITHUB_OUTPUT` itself or has its standard output redirected to it.

Text sent elsewhere (another file, `$GITHUB_ENV`, standard output), a shell
variable, a comment and a Python keyword argument are no writes. This reads
text, it does not run it: a write that can never execute still counts, and a
form not listed above is reported as missing.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import pathlib
import re

HEREDOC_RE = re.compile(r"<<(?!<)(-?)[ \t]*(?:'([\w.-]+)'|\"([\w.-]+)\"|\\?([\w.-]+))")
SEPARATOR_RE = re.compile(r";;|;|&&|\|\||(?<![<>&])&(?![>&])")
STDOUT_RE = re.compile(r"(?:&|(?:(?<=\s)|^)1|(?<![0-9&<>]))>>?(?![>&(])\|?[ \t]*")
STDOUT_DUP_RE = re.compile(r"(?<![0-9&<>])>&")
STDIN_RE = re.compile(r"(?<![0-9<])<(?![<&(])[ \t]*")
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
    "}": frozenset({"{"}),
    "done": frozenset({"for", "while", "until", "select"}),
    "fi": frozenset({"if"}),
    "esac": frozenset({"case"}),
}
MAX_BINDING_VALUES = 8
MASK = "\0"


@dataclass
class Command:
    """One shell statement: raw text, same-length text with quotes masked, bodies."""

    text: str
    flat: str
    heredocs: list[tuple[str, bool]] = field(default_factory=list)
    body: str = ""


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
    if top == "'":
        if ch == "'":
            stack.pop()
        return 1
    if ch == "\\":
        return 2
    if text.startswith("$(", i):
        stack.append(")")
        return 2
    if top == '"':
        if ch == '"':
            stack.pop()
        return 1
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
    """Return a shell word without its quotes and with `${X}` written as `$X`."""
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


def lead_words(stage: Command) -> list[str]:
    """Return the block and prefix words before the command of a stage."""
    found: list[str] = []
    for word in WORD_OR_BRACE_RE.findall(stage.text):
        if word in LEAD_WORDS or word in ("for", "case", "select"):
            found.append(word)
        elif not ASSIGN_WORD_RE.match(word):
            break
    return found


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


def stdout_targets(stage: Command) -> list[str]:
    """Return where a stage sends standard output: redirect targets and tee files."""
    targets: list[str] = []
    for match in STDOUT_RE.finditer(stage.flat):
        word = WORD_RE.match(stage.text, match.end())
        if word:
            targets.append(normal_word(word.group(0)))
    words = WORD_RE.findall(command_text(stage))
    if words[:1] == ["tee"]:
        targets.extend(normal_word(w) for w in words[1:] if not w.startswith("-"))
    return targets


def sends_stdout_away(command: Command) -> bool:
    """True when the last stage of a statement redirects standard output."""
    last = stage_parts(command)[-1]
    return bool(stdout_targets(last) or STDOUT_DUP_RE.search(last.flat))


def output_names(commands: list[Command]) -> set[str]:
    """Return the words that name the output file, aliases included."""
    names = {"$GITHUB_OUTPUT", "$env:GITHUB_OUTPUT"}
    for command in commands:
        alias = OUTPUT_ALIAS_RE.match(command.text)
        if alias:
            names.add("$" + alias.group(1))
    return names


def block_commands(commands: list[Command], closer_index: int) -> list[Command]:
    """Return the statements of the block that commands[closer_index] closes."""
    words = commands[closer_index].flat.split()
    openers = BLOCK_OPENERS.get(words[0] if words else "")
    if openers is None:
        return []
    closer = words[0]
    depth = 1
    for i in range(closer_index - 1, -1, -1):
        first = commands[i].flat.split()[:1]
        depth += first == [closer]
        lead = lead_words(commands[i])
        if commands[i].flat.split()[-1:] == ["{"] and "{" not in lead:
            lead.append("{")
        depth -= sum(1 for word in lead if word in openers)
        if depth <= 0:
            inner = commands[i:closer_index]
            return [item for item in inner if not sends_stdout_away(item)]
    return []


def copied_files(stage: Command) -> set[str]:
    """Return the files a stage reads: `< FILE` and the arguments of cat."""
    files: set[str] = set()
    for match in STDIN_RE.finditer(stage.flat):
        word = WORD_RE.match(stage.text, match.end())
        if word:
            files.add(normal_word(word.group(0)))
    words = WORD_RE.findall(command_text(stage))
    if words[:1] == ["cat"]:
        files.update(normal_word(word) for word in words[1:])
    return files


def writers_to(
    commands: list[Command], names: set[str]
) -> list[tuple[Command, list[Command]]]:
    """Return statements, each with the stages whose text reaches a file in names."""
    found: list[tuple[Command, list[Command]]] = []
    for index, command in enumerate(commands):
        stages = stage_parts(command)
        reach = [i for i, s in enumerate(stages) if names & set(stdout_targets(s))]
        if not reach:
            continue
        found.append((command, stages[: reach[-1] + 1]))
        found.extend(
            (item, stage_parts(item)) for item in block_commands(commands, index)
        )
    return found


def output_writers(commands: list[Command]) -> list[tuple[Command, list[Command]]]:
    """Return every statement whose text reaches GITHUB_OUTPUT, copies included."""
    names = output_names(commands)
    found = writers_to(commands, names)
    copied: set[str] = set()
    for _, stages in found:
        for stage in stages:
            copied |= copied_files(stage)
    return found + writers_to(commands, copied - names)


def expand(text: str, bindings: dict[str, list[str]]) -> list[str]:
    """Return text plus copies with each literal shell variable filled in."""
    found = [text]
    for name, values in bindings.items():
        tokens = (f"${{{name}}}", f"${name}")
        for item in list(found):
            if any(token in item for token in tokens):
                for value in values[:MAX_BINDING_VALUES]:
                    filled = item
                    for token in tokens:
                        filled = filled.replace(token, value)
                    found.append(filled)
    return found


def text_has_key(text: str, name: str) -> bool:
    """True when command text holds `NAME=` or `NAME<<` at the start of a word."""
    return bool(
        re.search(rf"(?:^|[\s\"']|\\n){re.escape(name)}(?:=|<<(?!<))", text, re.M)
    )


def line_has_key(text: str, name: str) -> bool:
    """True when a line of text starts with `NAME=` or `NAME<<`."""
    return bool(re.search(rf"^[ \t]*{re.escape(name)}(?:=|<<)", text, re.M))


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


def commands_write(
    writers: list[tuple[Command, list[Command]]],
    bindings: dict[str, list[str]],
    name: str,
) -> bool:
    """True when the text of one writer holds the key NAME."""
    for command, stages in writers:
        body = "" if runs_interpreter(command) else command.body
        if any(line_has_key(text, name) for text in expand(body, bindings)):
            return True
        for stage in stages:
            text = command_text(stage)
            keys = [normal_word(arg) + sep for sep, arg in PRINTF_KEY_RE.findall(text)]
            for candidate in expand("\n".join([text, *keys]), bindings):
                if text_has_key(candidate, name):
                    return True
    return False


def python_strings(source: str) -> list[str]:
    """Return the string constants of Python source, docstrings excluded."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    skipped = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in skipped
    ]


def prints_pairs(source: str) -> bool:
    """True when Python source has an f-string that starts `{key}=` or `{key}<<`."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    return any(
        isinstance(node, ast.JoinedStr)
        and len(node.values) > 1
        and isinstance(node.values[0], ast.FormattedValue)
        and isinstance(node.values[1], ast.Constant)
        and str(node.values[1].value).startswith(("=", "<<"))
        for node in ast.walk(tree)
    )


def python_writes(source: str, name: str, *, redirected: bool) -> bool:
    """True when Python source prints or writes the key NAME.

    Without a redirect the source must name GITHUB_OUTPUT in a string of its own.
    With `f"{key}={value}"` in the source, a string that is exactly NAME counts.
    """
    strings = python_strings(source)
    if not redirected and "GITHUB_OUTPUT" not in strings:
        return False
    if name in strings and prints_pairs(source):
        return True
    return any(line_has_key(text, name) for text in strings)


def shell_script_writes(source: str, name: str, *, redirected: bool) -> bool:
    """True when a shell script writes the key NAME; its own calls are not followed."""
    commands = split_script(source)
    writers = output_writers(commands)
    if redirected:
        writers += [
            (item, stage_parts(item))
            for item in commands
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
    for command, stages in writers:
        if body_writes(command, name, redirected=True):
            return True
        if any(script_writes(s, name, repo_root, redirected=True) for s in stages):
            return True
    return any(
        body_writes(command, name, redirected=False)
        or any(
            script_writes(stage, name, repo_root, redirected=False)
            for stage in stage_parts(command)
        )
        for command in commands
    )
