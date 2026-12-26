# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Parse a command line that mixes options and file names, on every supported Python.

`parse_args()` refuses `FILE --opt FILE` when the files are `nargs="*"` or `"+"`.
`parse_intermixed_args()` accepts it, but Python 3.10 to 3.12.3 (measured; not
3.12.14, 3.13.15 or 3.14.10) read an option after `--` as an option:
`-- --self-test` ran the self-test in place of a check of the file `--self-test`.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import sys


def parse_mixed_args(
    parser: argparse.ArgumentParser, argv: Sequence[str] | None = None
) -> argparse.Namespace:
    """Parse argv (default: the process arguments) with options and files in any order.

    When a word after `--` starts like an option, parse_args() reads the line, because it
    keeps that word a file everywhere. It then refuses `FILE --opt FILE` before the
    `--` with a usage error; it never takes a file for an option.
    """
    words = list(sys.argv[1:]) if argv is None else list(argv)
    after = words[words.index("--") + 1 :] if "--" in words else []
    if any(word.startswith(tuple(parser.prefix_chars)) for word in after):
        return parser.parse_args(words)
    return parser.parse_intermixed_args(words)
