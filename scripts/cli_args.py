# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Parse a command line that mixes options and file names, on every supported Python.

`parse_args()` refuses `FILE --opt FILE` when the files are `nargs="*"` or `"+"`.
`parse_intermixed_args()` accepts it, but Python 3.10 to 3.12.3 (measured; not
3.12.14, 3.13.15 or 3.14.10) read an option after `--` as an option:
`-- --self-test` ran the self-test in place of a check of the file `--self-test`.
So each word after the first `--` gets a mark that no option starts with, and the
parser takes the mark off again when it stores the word.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import sys
from typing import NoReturn

# No word of a command line can hold this character.
FILE_MARK = "\0"


def unmarked(convert: Callable[[str], object] | None) -> Callable[[str], object]:
    """Return the `type` of a positional argument, for a word that can have the mark."""

    def read(word: str) -> object:
        """Take the mark off, then convert the word."""
        word = word.removeprefix(FILE_MARK)
        return word if convert is None else convert(word)

    read.__name__ = getattr(convert, "__name__", "str")
    return read


def parse_marked(
    parser: argparse.ArgumentParser, words: list[str]
) -> argparse.Namespace:
    """Parse words of which some have the mark; a usage error shows them without it."""
    report = parser.error
    files = [action for action in parser._actions if not action.option_strings]
    types = [action.type for action in files]

    def refuse(message: str) -> NoReturn:
        """Report a usage error in the words that the user gave."""
        report(message.replace(repr(FILE_MARK)[1:-1], "").replace(FILE_MARK, ""))

    setattr(parser, "error", refuse)
    for action in files:
        action.type = unmarked(action.type)
    try:
        return parser.parse_intermixed_args(words)
    finally:
        delattr(parser, "error")
        for action, convert in zip(files, types):
            action.type = convert


def parse_mixed_args(
    parser: argparse.ArgumentParser, argv: Sequence[str] | None = None
) -> argparse.Namespace:
    """Parse argv (default: the process arguments) with options and files in any order.

    Every word after the first `--` is a file, also when it looks like an option.
    """
    words = list(sys.argv[1:]) if argv is None else list(argv)
    if "--" not in words:
        return parser.parse_intermixed_args(words)
    after = words.index("--") + 1
    marked = [FILE_MARK + word for word in words[after:]]
    return parse_marked(parser, words[:after] + marked)
