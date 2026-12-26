# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Find the key of a step output, `NAME=` or `NAME<<`, in a text.

Used by scripts/step_output_writes.py and scripts/python_output_writes.py. A
text may name variables as `$x` or `${x}`; the caller gives their known values.
"""

from __future__ import annotations

from collections import Counter
import re

# A key that repeats many variables with many values can be spelled in very many
# ways. Above this count it is reported as missing.
KEY_STATES_MAX = 4096
# The start of a line. The runner keeps blanks: `  v=1` sets the output `  v`.
LINE_START = r"^"
KEY_END = r"(?:=|<<(?!<))"
KEY_TEMPLATE = r"((?:[\w.-]|\$\{\w+\}|\$(?=\w))+)"
KEY_TOKEN_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)|([\w.-]+)")


# The length of a name spelled so far, and the values of the variables used twice.
KeyState = tuple[int, tuple[tuple[str, str], ...]]


def key_matches(template: str, name: str, bindings: dict[str, list[str]]) -> bool:
    """True when a key such as `${a}_$b` can spell NAME with the known values.

    It tracks the lengths of NAME that are spelled so far and builds no list of
    combinations. A variable used twice keeps the value of its first use.
    """
    tokens = KEY_TOKEN_RE.findall(template)
    uses = Counter(braced or plain for braced, plain, _ in tokens)
    states: set[KeyState] = {(0, ())}
    for braced, plain, literal in tokens:
        variable = braced or plain
        values = [literal] if literal else bindings.get(variable, [])
        lowered = {value.lower() for value in values}
        repeated = variable if uses[variable] > 1 and not literal else ""
        states = {
            after
            for state in states
            for after in key_steps(state, repeated, lowered, name.lower())
        }
        if len(states) > KEY_STATES_MAX:
            return False
    return any(at == len(name) for at, _ in states)


def key_steps(
    state: KeyState, repeated: str, values: set[str], name: str
) -> list[KeyState]:
    """Return the states after one more part of a key; REPEATED names a variable used twice."""
    at, chosen = state
    if not repeated:
        return [(at + len(v), chosen) for v in values if name.startswith(v, at)]
    fixed = dict(chosen).get(repeated)
    if fixed is not None:
        return [(at + len(fixed), chosen)] if name.startswith(fixed, at) else []
    return [
        (at + len(v), (*chosen, (repeated, v)))
        for v in values
        if name.startswith(v, at)
    ]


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
