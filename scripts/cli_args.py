# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Parse a command line that mixes options and file names, on every supported Python.

`parse_args()` refuses `FILE --opt FILE` when the files are `nargs="*"` or `"+"`.
`parse_intermixed_args()` accepts it, but Python 3.10 to 3.12.3 (measured; not
3.12.14, 3.13.15 or 3.14.10) read an option after `--` as an option:
`-- --self-test` ran the self-test in place of a check of the file `--self-test`.

Python 3.10, 3.11 and 3.12.3 drop a second `--` after another positional than the files
(`VERSION -- --`): both methods lose it there, so a file named `--` is not checked.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import sys


class Refused(Exception):
    """A command line that parse_args() reports as a usage error."""


def parse_or_none(
    parser: argparse.ArgumentParser, words: list[str]
) -> argparse.Namespace | None:
    """Return what parse_args() reads, None in place of its usage error."""

    def refuse(message: str) -> None:
        """Raise in place of printing the usage and leaving the process."""
        raise Refused(message)

    setattr(parser, "error", refuse)
    try:
        return parser.parse_args(words)
    except (Refused, argparse.ArgumentError):
        return None
    finally:
        delattr(parser, "error")


def parse_mixed_args(
    parser: argparse.ArgumentParser, argv: Sequence[str] | None = None
) -> argparse.Namespace:
    """Parse argv (default: the process arguments) with options and files in any order.

    When a word after `--` looks like an option, parse_args() reads the line first,
    because it keeps that word a file everywhere. It refuses a line with `FILE --opt`
    before the `--` on some versions; parse_intermixed_args() reads that one right.
    """
    words = list(sys.argv[1:]) if argv is None else list(argv)
    after = words[words.index("--") + 1 :] if "--" in words else []
    marks = ("--", *parser.prefix_chars)
    if any(word.startswith(marks) for word in after):
        found = parse_or_none(parser, words)
        if found is not None:
            return found
    return parser.parse_intermixed_args(words)
