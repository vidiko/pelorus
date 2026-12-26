#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check that Python scripts parse command lines safely with stdlib argparse.

Rules:
1. Every sys.argv reference must be sys.argv[0] or sys.argv[1:] passed directly
   as a call argument (e.g. main(sys.argv[1:])).
2. Any Subscript, .index() or .pop() call, or "in", "not in", "==" or "!=" comparison on a variable named
   argv, or a name bound to argv or a list/tuple/deque copy of it, is prohibited in any module that has a command line (it reads sys.argv or
   defines main or parse_args) and does not import argparse, and inside a
   function named main or parse_args in every module (argparse owns the command
   line there; a hand check next to it bypasses the parser). A module without a
   command line, such as a test helper whose argv is a recorded subprocess call,
   is out of scope.
3. An ArgumentParser with at least one option and a positional nargs shape that
   fails mixed positional/option order ('FILE --opt FILE') must call
   parse_mixed_args() from scripts/cli_args.py, not parse_args() and not
   parse_intermixed_args(): Python 3.10 to 3.12.3 read an option after '--' as
   an option in the latter. Measured failing shapes of parse_args():
   nargs '*', '+' and an int >= 2 on Python 3.10 to 3.15; '?' when the parser has
   two or more positionals on 3.10 to 3.12.3, no longer on 3.12.14. Parsers using
   add_subparsers(), argparse.REMAINDER,
   argparse.PARSER, or a positional in add_mutually_exclusive_group() are exempt
   because parse_intermixed_args() raises TypeError on them.
   Limits (Rule 3): follows parser variables (module-level ones into functions),
   plain aliases, argument groups, parents=[...] lists, and module-level helper
   functions returning a parser; parsers imported from other modules, passed as
   parameters, stored on attributes/containers, or configured via non-literal
   flag names, dynamic nargs, or *args/**kwargs, and a bound method kept in a
   name (parse = parser.parse_args) are not followed.

Usage:
    python3 -I scripts/check-python-argv.py
    python3 -I scripts/check-python-argv.py [path/to/file.py ...]
    python3 -I scripts/check-python-argv.py --self-test
"""

from __future__ import annotations

import argparse
import ast
import contextlib
from dataclasses import dataclass, field
import io
import pathlib
import shutil
import subprocess  # nosec B404 - fixed git argv, no shell, explicit deadline
import sys
from unittest import mock

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from cli_args import parse_mixed_args  # noqa: E402

DESCRIPTION = "Check that Python scripts parse command lines with stdlib argparse."

# Explicitly excepted files with justification:
EXCEPTIONS: dict[str, str] = {
    ".config/agent/hooks/block_evasion.py": "Praetor-managed hook, not edited by policy",
    "ffmpeg-patches/test/doc-recipes-stub-ffmpeg.py": "FFmpeg CLI stand-in mimicking FFmpeg argument syntax",
}

CLI_FUNCTIONS = frozenset({"main", "parse_args"})
# Methods that read the command line by hand when called on argv or a copy of it.
ARGV_READ_METHODS = frozenset({"index", "pop"})
# Calls that copy argv into a new name the checker then follows (args = list(argv)).
ARGV_COPY_CALLS = frozenset({"list", "tuple", "deque"})
# Sources above this size are reported, not parsed: bounds the AST walks (largest tracked file ~264 KB).
MAX_SOURCE_BYTES = 1 << 20
# Comparisons that read the command line by hand; `argv is None` stays allowed.
ARGV_COMPARE_OPS: dict[type[ast.cmpop], str] = {
    ast.In: "in", ast.NotIn: "not in", ast.Eq: "==", ast.NotEq: "!=",
}

SELF_TEST_CASES: list[tuple[str, str, int]] = [
    (
        "argv_copy_pop_loop",
        "import sys\ndef main(argv):\n    args = list(argv)\n    while args:\n        arg = args.pop(0)\n"
        "        if arg == '--root' and args:\n            return args.pop(0)\n    return None\n"
        "if __name__ == '__main__':\n    sys.exit(main(sys.argv[1:]))\n",
        2,
    ),
    (
        "renamed_param_receives_argv",
        "import sys\ndef run(args):\n    return args[0]\nif __name__ == '__main__':\n    sys.exit(run(sys.argv[1:]))\n",
        1,
    ),
    (
        "keyword_param_receives_argv_alias",
        "import sys\ndef main(argv):\n    return run(opts=argv)\ndef run(opts):\n    return opts.pop()\n",
        1,
    ),
    (
        "long_alias_chain_subscript",
        # Written last link first, so each alias pass resolves one more name.
        "def main(argv):\n"
        + "".join(
            f"    a{i} = {'argv' if i == 0 else f'a{i - 1}'}\n"
            for i in reversed(range(12))
        )
        + "    return a11[0]\n",
        1,
    ),
    (
        "argv_alias_chain_subscript",
        "def main(argv):\n    rest = argv\n    more: list = tuple(rest)\n    return more[0]\n",
        1,
    ),
    (
        "argparse_result_not_alias",
        "import argparse\ndef main(argv):\n    args = argparse.ArgumentParser().parse_args(argv)\n"
        "    return args.items[0]\n",
        0,
    ),
    (
        "argparse_module_main_equality_bypass",
        "import argparse\ndef main(argv=None):\n    if argv == ['--self-test']:\n        return 0\n"
        "    if argv is None:\n        return 1\n    return argparse.ArgumentParser().parse_args(argv)\n",
        1,
    ),
    (
        "library_recorded_subprocess_argv",
        "def run(argv, timeout_s):\n    if '-b:v' in argv:\n        return argv[1]\n    return None\n",
        0,
    ),
    (
        "cli_module_helper_hand_check",
        "import sys\ndef parse(argv):\n    return argv[1]\nif __name__ == '__main__':\n"
        "    sys.exit(parse(sys.argv[1:]))\n",
        1,
    ),
    (
        "argparse_module_main_hand_check",
        "import argparse\ndef main(argv):\n    if argv and argv[0].endswith('.py'):\n"
        "        argv = argv[1:]\n    return argparse.ArgumentParser().parse_args(argv)\n",
        2,
    ),
    (
        "argparse_module_main_in_check",
        "import argparse\ndef main(argv):\n    if '--self-test' in argv:\n        return 0\n"
        "    return argparse.ArgumentParser().parse_args(argv)\n",
        1,
    ),
    (
        "argparse_module_helper_command_list",
        "import argparse\ndef run(argv):\n    return argv[0]\n",
        0,
    ),
    (
        "argv_index",
        "def main(argv):\n    return argv.index('--flag')\n",
        1,
    ),
    (
        "argv_subscript",
        "def main(argv):\n    return argv[1]\n",
        1,
    ),
    (
        "argv_in",
        "def main(argv):\n    if '--flag' in argv:\n        return 0\n    return 1\n",
        1,
    ),
    (
        "sys_argv_subscript",
        "import sys\nx = sys.argv[1]\n",
        1,
    ),
    (
        "sys_argv_in",
        "import sys\nif '--flag' in sys.argv:\n    pass\n",
        1,
    ),
    (
        "sys_argv_slice_outside_call",
        "import sys\nx = sys.argv[1:]\n",
        1,
    ),
    (
        "argparse_clean",
        "import argparse\nparser = argparse.ArgumentParser()\nargs = parser.parse_args()\n",
        0,
    ),
    (
        "sys_argv_passthrough",
        "import argparse\nimport sys\ndef main(argv=None):\n    parser = argparse.ArgumentParser()\n    return 0\nif __name__ == '__main__':\n    sys.exit(main(sys.argv[1:]))\n",
        0,
    ),
    (
        "sys_argv_0_allowed",
        "import argparse\nimport sys\nprog = sys.argv[0]\n",
        0,
    ),
    (
        "intermixed_star_refused",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('files', nargs='*')\n"
        "    return p.parse_args(argv)\n",
        1,
    ),
    (
        "intermixed_plus_refused",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('files', nargs='+')\n"
        "    return p.parse_args(argv)\n",
        1,
    ),
    (
        "intermixed_int2_refused",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('pair', nargs=2)\n"
        "    return p.parse_args(argv)\n",
        1,
    ),
    (
        "intermixed_two_optional_pos_refused",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--self-test', action='store_true')\n"
        "    p.add_argument('remote', nargs='?')\n    p.add_argument('url', nargs='?')\n"
        "    return p.parse_args(argv)\n",
        1,
    ),
    (
        "intermixed_plain_alias_refused",
        "import argparse\np = argparse.ArgumentParser()\nq = p\nq.add_argument('--o')\n"
        "p.add_argument('f', nargs='*')\nq.parse_args()\n",
        1,
    ),
    (
        "intermixed_in_block_headers_refused",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--o')\n    p.add_argument('f', nargs='*')\n"
        "    if p.parse_args(argv).o:\n        pass\n"
        "    while p.parse_args(argv).o:\n        pass\n"
        "    for _ in p.parse_args(argv).f:\n        pass\n"
        "    with open(p.parse_args(argv).o):\n        pass\n"
        "    match p.parse_args(argv).o:\n        case 'a' if p.parse_args(argv).f:\n            pass\n",
        6,
    ),
    (
        "intermixed_parents_refused",
        "import argparse\nc = argparse.ArgumentParser(add_help=False)\nc.add_argument('--o')\n"
        "p = argparse.ArgumentParser(parents=[c])\np.add_argument('f', nargs='*')\np.parse_args()\n",
        1,
    ),
    (
        "intermixed_prefix_chars_refused",
        "import argparse\np = argparse.ArgumentParser(prefix_chars='+')\np.add_argument('+o')\n"
        "p.add_argument('f', nargs='*')\np.parse_args()\n",
        1,
    ),
    (
        "intermixed_nargs_attribute_refused",
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--o')\n"
        "p.add_argument('f', nargs=argparse.ZERO_OR_MORE)\np.parse_args()\n",
        1,
    ),
    (
        "intermixed_option_in_if_and_else_refused",
        "import argparse\np = argparse.ArgumentParser()\nif x:\n    p.add_argument('--o')\n"
        "else:\n    p.add_argument('f', nargs='*')\np.parse_args()\n",
        1,
    ),
    (
        "intermixed_option_in_try_and_finally_refused",
        "import argparse\np = argparse.ArgumentParser()\ntry:\n    p.add_argument('--o')\n"
        "finally:\n    p.add_argument('f', nargs='*')\np.parse_args()\n",
        1,
    ),
    (
        "intermixed_parent_positional_refused",
        "import argparse\nc = argparse.ArgumentParser(add_help=False)\nc.add_argument('f', nargs='*')\n"
        "p = argparse.ArgumentParser(parents=[c])\np.add_argument('--o')\np.parse_args()\n",
        1,
    ),
    (
        "intermixed_parent_remainder_exempt",
        "import argparse\nc = argparse.ArgumentParser(add_help=False)\n"
        "c.add_argument('r', nargs=argparse.REMAINDER)\np = argparse.ArgumentParser(parents=[c])\n"
        "p.add_argument('--o')\np.add_argument('f', nargs='*')\np.parse_args()\n",
        0,
    ),
    (
        "intermixed_module_parser_used_in_function_refused",
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--o')\n"
        "p.add_argument('f', nargs='*')\ndef main():\n    return p.parse_args()\n",
        1,
    ),
    (
        "intermixed_module_name_shadowed_by_parameter_clean",
        "import argparse\np = argparse.ArgumentParser()\np.add_argument('--o')\n"
        "p.add_argument('f', nargs='*')\ndef run(p):\n    return p.parse_args()\n",
        0,
    ),
    (
        "intermixed_reverse_helper_chain_refused",
        "import argparse\ndef a():\n    return b()\ndef b():\n    return c()\ndef c():\n    return d()\n"
        "def d():\n    p = argparse.ArgumentParser()\n    p.add_argument('--o')\n"
        "    p.add_argument('f', nargs='*')\n    return p\ndef main():\n    return a().parse_args()\n",
        1,
    ),
    (
        "intermixed_helper_returned_refused",
        "import argparse\ndef build_parser():\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('files', nargs='*')\n    return p\n"
        "def main(argv=None):\n    return build_parser().parse_args(argv)\n",
        1,
    ),
    (
        "intermixed_group_option_refused",
        "from argparse import ArgumentParser, ZERO_OR_MORE\n"
        "def main(argv=None):\n    p = ArgumentParser()\n    g = p.add_argument_group('g')\n"
        "    g.add_argument('--opt')\n    p.add_argument('files', nargs=ZERO_OR_MORE)\n"
        "    return p.parse_args(argv)\n",
        1,
    ),
    (
        "direct_intermixed_star_refused",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('files', nargs='*')\n"
        "    return p.parse_intermixed_args(argv)\n",
        1,
    ),
    (
        "mixed_helper_star_accepted",
        "import argparse\nfrom cli_args import parse_mixed_args\n"
        "def main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('files', nargs='*')\n"
        "    return parse_mixed_args(p, argv)\n",
        0,
    ),
    (
        "single_optional_pos_accepted",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('file', nargs='?')\n"
        "    return p.parse_args(argv)\n",
        0,
    ),
    (
        "two_required_pos_accepted",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('src')\n    p.add_argument('dst')\n"
        "    return p.parse_args(argv)\n",
        0,
    ),
    (
        "nargs_one_pos_accepted",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('src', nargs=1)\n"
        "    p.add_argument('dst', nargs=1)\n    return p.parse_args(argv)\n",
        0,
    ),
    (
        "pos_without_options_accepted",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('files', nargs='*')\n    return p.parse_args(argv)\n",
        0,
    ),
    (
        "subparsers_exempt",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_subparsers(dest='cmd')\n"
        "    p.add_argument('files', nargs='*')\n    return p.parse_args(argv)\n",
        0,
    ),
    (
        "mutex_positional_exempt",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    g = p.add_mutually_exclusive_group()\n"
        "    g.add_argument('one', nargs='?')\n    p.add_argument('files', nargs='*')\n"
        "    return p.parse_args(argv)\n",
        0,
    ),
    (
        "remainder_exempt",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('cmd', nargs=argparse.REMAINDER)\n"
        "    return p.parse_args(argv)\n",
        0,
    ),
    (
        "parser_nargs_exempt",
        "import argparse\ndef main(argv=None):\n    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--opt')\n    p.add_argument('cmd', nargs=argparse.PARSER)\n"
        "    return p.parse_args(argv)\n",
        0,
    ),
]


# Undecodable sources: each must give one finding, never a traceback.
SELF_TEST_BYTES_CASES: list[tuple[str, bytes]] = [
    ("invalid_utf8_source", b"x = '\xe9'\n"),
    ("null_byte_source", b"x = 1\x00\n"),
    ("unknown_coding_source", b"# -*- coding: bogus -*-\nx = 1\n"),
    ("oversized_source", b"#" * (MAX_SOURCE_BYTES + 1)),
]


def is_sys_argv_0(node: ast.Subscript) -> bool:
    """Return True if node is sys.argv[0]."""
    return (
        isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "sys"
        and node.value.attr == "argv"
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == 0
    )


def is_sys_argv_1_slice(node: ast.Subscript) -> bool:
    """Return True if node is sys.argv[1:]."""
    return (
        isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "sys"
        and node.value.attr == "argv"
        and isinstance(node.slice, ast.Slice)
        and isinstance(node.slice.lower, ast.Constant)
        and node.slice.lower.value == 1
        and node.slice.upper is None
        and node.slice.step is None
    )


def imports_argparse_module(tree: ast.AST) -> bool:
    """Return True if the module imports argparse."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "argparse" for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom) and node.module == "argparse":
            return True
    return False


def is_sys_argv(node: ast.AST) -> bool:
    """Return True if node is the attribute sys.argv."""
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
        and node.attr == "argv"
    )


def cli_scope_of(tree: ast.AST) -> tuple[set[int], bool]:
    """Return ids of nodes inside main/parse_args, and whether the module has a command line."""
    has_cli = any(is_sys_argv(n) for n in ast.walk(tree))
    scope: set[int] = set()
    for func in ast.walk(tree):
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) and func.name in CLI_FUNCTIONS:
            has_cli = True
            for stmt in func.body:
                scope.update(id(n) for n in ast.walk(stmt))
    return scope, has_cli


def sys_argv_violation(node: ast.AST, parent_map: dict[ast.AST, ast.AST], path: str) -> str | None:
    """Rule 1: return a finding for an unapproved sys.argv use, else None."""
    parent = parent_map.get(node)
    if not isinstance(parent, ast.Subscript):
        return f"{path}:{getattr(node, 'lineno', 1)}: unapproved sys.argv reference"
    if is_sys_argv_0(parent):
        return None
    if not is_sys_argv_1_slice(parent):
        return f"{path}:{parent.lineno}: unapproved sys.argv subscript"
    grandparent = parent_map.get(parent)
    if isinstance(grandparent, ast.Call) and parent in grandparent.args:
        return None
    return f"{path}:{parent.lineno}: sys.argv[1:] used outside call argument"


def is_argv_name(node: ast.AST, names: frozenset[str] = frozenset({"argv"})) -> bool:
    """Return True if node is a Name called argv or bound to a copy of it."""
    return isinstance(node, ast.Name) and node.id in names


def copies_argv(value: ast.AST | None, names: set[str]) -> bool:
    """Return True if value is an argv name or a list/tuple/deque copy of one."""
    if isinstance(value, ast.Name):
        return value.id in names
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id in ARGV_COPY_CALLS
        and len(value.args) == 1
        and isinstance(value.args[0], ast.Name)
        and value.args[0].id in names
    )


def passes_argv(arg: ast.AST, names: set[str]) -> bool:
    """Return True if a call argument is sys.argv[1:] or an argv name."""
    if isinstance(arg, ast.Subscript) and is_sys_argv_1_slice(arg):
        return True
    return isinstance(arg, ast.Name) and arg.id in names


def receiving_params(call: ast.Call, funcs: dict[str, ast.arguments], names: set[str]) -> set[str]:
    """Return the parameters of a module function that receive argv at this call."""
    if not isinstance(call.func, ast.Name) or call.func.id not in funcs:
        return set()
    spec = funcs[call.func.id]
    positional = [a.arg for a in spec.posonlyargs + spec.args]
    found = {positional[i] for i, arg in enumerate(call.args) if i < len(positional) and passes_argv(arg, names)}
    found.update(kw.arg for kw in call.keywords if kw.arg and passes_argv(kw.value, names))
    return found


def argv_aliases(tree: ast.AST) -> frozenset[str]:
    """Return argv plus every name bound to argv: a copy (args = list(argv)) or a parameter
    that receives sys.argv[1:] or an argv name (main(sys.argv[1:]) -> def main(args))."""
    names = {"argv"}
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.AnnAssign, ast.Call))]
    funcs = {
        n.name: n.args for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    # Each productive pass adds at least one name, so len(nodes) + 1 passes reach the fixed point.
    for _ in range(len(nodes) + 1):
        before = len(names)
        for node in nodes:
            if isinstance(node, ast.Call):
                names.update(receiving_params(node, funcs, names))
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if copies_argv(node.value, names):
                names.update(t.id for t in targets if isinstance(t, ast.Name))
        if len(names) == before:
            break
    return frozenset(names)


def argv_violations(node: ast.AST, path: str, names: frozenset[str] = frozenset({"argv"})) -> list[str]:
    """Rule 2: return findings for hand-parsed argv at node."""
    line = getattr(node, "lineno", 1)
    if isinstance(node, ast.Subscript) and is_argv_name(node.value, names):
        return [f"{path}:{line}: subscript on argv (hand-parsed argv)"]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ARGV_READ_METHODS
        and is_argv_name(node.func.value, names)
    ):
        return [f"{path}:{line}: argv.{node.func.attr}() call (hand-parsed argv)"]
    if not isinstance(node, ast.Compare):
        return []
    found: list[str] = []
    for name in [node.left] + node.comparators:
        if is_argv_name(name, names):
            found.extend(
                f"{path}:{line}: '{ARGV_COMPARE_OPS[type(op)]}' comparison on argv (hand-parsed argv)"
                for op in node.ops
                if type(op) in ARGV_COMPARE_OPS
            )
    return found


SYMBOL_NARGS: dict[str, str] = {
    "OPTIONAL": "?",
    "ZERO_OR_MORE": "*",
    "ONE_OR_MORE": "+",
    "REMAINDER": "exempt",
    "PARSER": "exempt",
}
# Rule 3: parser methods that misread a line that mixes options and files.
REFUSED_PARSE_CALLS = {
    "parse_args": "refuses 'FILE --opt FILE'",
    "parse_intermixed_args": "reads '-- --opt' as an option on Python 3.10 to 3.12.3",
}
TRY_STMT_TYPES = (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)


@dataclass
class ArgparseImports:
    """Module-level aliases for argparse, ArgumentParser, and nargs constants."""

    modules: set[str] = field(default_factory=set)
    parsers: set[str] = field(default_factory=set)
    constants: dict[str, str] = field(default_factory=dict)


@dataclass
class ParserSpec:
    """Tracked option and positional shape of an ArgumentParser instance."""

    prefix_chars: str = "-"
    has_option: bool = False
    positional_nargs: list[str] = field(default_factory=list)
    exempt: bool = False

    def clone(self) -> ParserSpec:
        """Copy parser state when returned from a local helper function."""
        return ParserSpec(
            prefix_chars=self.prefix_chars,
            has_option=self.has_option,
            positional_nargs=list(self.positional_nargs),
            exempt=self.exempt,
        )


def collect_argparse_imports(tree: ast.AST) -> ArgparseImports:
    """Collect imported aliases for argparse, ArgumentParser, and nargs symbols."""
    imports = ArgparseImports()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "argparse":
                    imports.modules.add(alias.asname or "argparse")
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module == "argparse"
        ):
            for alias in node.names:
                local = alias.asname or alias.name
                if alias.name == "ArgumentParser":
                    imports.parsers.add(local)
                elif alias.name in SYMBOL_NARGS:
                    imports.constants[local] = alias.name
    return imports


def make_parser_spec(call: ast.Call, imports: ArgparseImports) -> ParserSpec | None:
    """Return a fresh ParserSpec when call constructs an ArgumentParser, else None."""
    is_direct = isinstance(call.func, ast.Name) and call.func.id in imports.parsers
    is_attr = (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "ArgumentParser"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id in imports.modules
    )
    if not (is_direct or is_attr):
        return None
    prefix = "-"
    for kw in call.keywords:
        if (
            kw.arg == "prefix_chars"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
            and kw.value.value
        ):
            prefix = kw.value.value
    return ParserSpec(prefix_chars=prefix)


def classify_nargs(node: ast.AST | None, imports: ArgparseImports) -> str:
    """Classify an add_argument nargs= AST expression into its measured bucket."""
    if node is None:
        return "None"
    if isinstance(node, ast.Constant):
        val = node.value
        if val is None:
            return "None"
        if val in {"?", "*", "+"}:
            return str(val)
        if val in {"...", "A..."}:
            return "exempt"
        if isinstance(val, int) and not isinstance(val, bool):
            return "int>=2" if val >= 2 else ("1" if val == 1 else "0")
        return "unknown"
    if isinstance(node, ast.Name) and node.id in imports.constants:
        return SYMBOL_NARGS[imports.constants[node.id]]
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in imports.modules
        and node.attr in SYMBOL_NARGS
    ):
        return SYMBOL_NARGS[node.attr]
    return "unknown"


def record_add_argument(
    call: ast.Call,
    spec: ParserSpec,
    is_mutex: bool,
    imports: ArgparseImports,
) -> None:
    """Update spec for one add_argument call on a parser or argument group."""
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(
        kw.arg is None for kw in call.keywords
    ):
        return
    if not call.args:
        return
    first = call.args[0]
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return
    if first.value and first.value[0] in spec.prefix_chars:
        spec.has_option = True
        return
    if is_mutex:
        spec.exempt = True
        return
    nargs_node = next((kw.value for kw in call.keywords if kw.arg == "nargs"), None)
    kind = classify_nargs(nargs_node, imports)
    if kind == "exempt":
        spec.exempt = True
    else:
        spec.positional_nargs.append(kind)


def requires_intermixed(spec: ParserSpec) -> bool:
    """Return True when spec has an option and a positional nargs that fails mixed argv."""
    if spec.exempt or not spec.has_option:
        return False
    if any(kind in {"*", "+", "int>=2"} for kind in spec.positional_nargs):
        return True
    return "?" in spec.positional_nargs and len(spec.positional_nargs) >= 2


def header_statements(stmt: ast.stmt) -> list[ast.stmt]:
    """Return the header expressions of a compound statement as expression statements."""
    exprs: list[ast.expr] = []
    if isinstance(stmt, (ast.If, ast.While)):
        exprs = [stmt.test]
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        exprs = [stmt.iter]
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        exprs = [item.context_expr for item in stmt.items]
    elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
        exprs = [stmt.subject, *(c.guard for c in stmt.cases if c.guard is not None)]
    return [ast.copy_location(ast.Expr(value=expr), expr) for expr in exprs]


def scope_simple_statements(
    scope: ast.Module | ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.stmt]:
    """Flatten one scope's statements and block headers in order, without nested defs."""
    result: list[ast.stmt] = []
    stack: list[ast.stmt] = list(reversed(scope.body))
    for _ in range(sum(1 for _ in ast.walk(scope))):
        if not stack:
            break
        stmt = stack.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        result.extend(header_statements(stmt))
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            stack.extend(reversed([*stmt.body, *stmt.orelse]))
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            stack.extend(reversed(stmt.body))
        elif isinstance(stmt, TRY_STMT_TYPES):
            children = [
                *stmt.body,
                *(s for handler in stmt.handlers for s in handler.body),
                *stmt.orelse,
                *stmt.finalbody,
            ]
            stack.extend(reversed(children))
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            stack.extend(reversed([s for case in stmt.cases for s in case.body]))
        else:
            result.append(stmt)
    return result


def stmt_calls_postorder(stmt: ast.stmt) -> list[ast.Call]:
    """Return Call nodes in a simple statement inner-first, skipping nested lambdas."""
    ordered: list[ast.AST] = []
    stack: list[tuple[ast.AST, bool]] = [(stmt, False)]
    for _ in range(sum(1 for _ in ast.walk(stmt)) * 2 + 1):
        if not stack:
            break
        node, expanded = stack.pop()
        if expanded:
            ordered.append(node)
            continue
        stack.append((node, True))
        for child in reversed(list(ast.iter_child_nodes(node))):
            if not isinstance(child, ast.Lambda):
                stack.append((child, False))
    return [node for node in ordered if isinstance(node, ast.Call)]


def add_parent_parsers(
    call: ast.Call,
    spec: ParserSpec,
    env: dict[str, tuple[ParserSpec, bool]],
    helpers: dict[str, ParserSpec],
) -> None:
    """Copy the arguments of literal parents=[...] entries into a new parser's spec."""
    listed = next((kw.value for kw in call.keywords if kw.arg == "parents"), None)
    if not isinstance(listed, (ast.List, ast.Tuple)):
        return
    for item in listed.elts:
        parent: ParserSpec | None = None
        if isinstance(item, ast.Name) and item.id in env:
            parent = env[item.id][0]
        elif isinstance(item, ast.Call) and isinstance(item.func, ast.Name):
            parent = helpers.get(item.func.id)
        if parent is not None:
            spec.has_option = spec.has_option or parent.has_option
            spec.exempt = spec.exempt or parent.exempt
            spec.positional_nargs.extend(parent.positional_nargs)


def resolve_parser_expr(
    expr: ast.AST,
    env: dict[str, tuple[ParserSpec, bool]],
    helpers: dict[str, ParserSpec],
    imports: ArgparseImports,
) -> tuple[ParserSpec, bool] | None:
    """Resolve an expression to (ParserSpec, is_mutually_exclusive_group), or None."""
    if isinstance(expr, ast.Name):
        return env.get(expr.id)
    if not isinstance(expr, ast.Call):
        return None
    created = make_parser_spec(expr, imports)
    if created is not None:
        add_parent_parsers(expr, created, env, helpers)
        return created, False
    if isinstance(expr.func, ast.Name) and expr.func.id in helpers:
        return helpers[expr.func.id].clone(), False
    if (
        isinstance(expr.func, ast.Attribute)
        and isinstance(expr.func.value, ast.Name)
        and expr.func.value.id in env
    ):
        base_spec, _ = env[expr.func.value.id]
        if expr.func.attr == "add_argument_group":
            return base_spec, False
        if expr.func.attr == "add_mutually_exclusive_group":
            return base_spec, True
    return None


def inherited_parsers(
    scope: ast.Module | ast.FunctionDef | ast.AsyncFunctionDef,
    outer: dict[str, tuple[ParserSpec, bool]],
) -> dict[str, tuple[ParserSpec, bool]]:
    """Copy the module-level parsers a function sees; its parameters hide them."""
    if isinstance(scope, ast.Module):
        return outer
    spec = scope.args
    hidden = {
        arg.arg
        for arg in [
            *spec.posonlyargs,
            *spec.args,
            *spec.kwonlyargs,
            spec.vararg,
            spec.kwarg,
        ]
        if arg is not None
    }
    # A parser and its argument groups share one spec; the copies must share one too.
    copies = {id(parser): parser.clone() for parser, _ in outer.values()}
    return {
        name: (copies[id(parser)], is_mutex)
        for name, (parser, is_mutex) in outer.items()
        if name not in hidden
    }


def parse_args_finding(
    call: ast.Call,
    env: dict[str, tuple[ParserSpec, bool]],
    helpers: dict[str, ParserSpec],
    imports: ArgparseImports,
) -> bool:
    """Record what a method call adds to its parser; True for a refused parse call."""
    if not isinstance(call.func, ast.Attribute):
        return False
    resolved = resolve_parser_expr(call.func.value, env, helpers, imports)
    if resolved is None:
        return False
    spec, is_mutex = resolved
    if call.func.attr == "add_subparsers":
        spec.exempt = True
    elif call.func.attr == "add_argument":
        record_add_argument(call, spec, is_mutex, imports)
    return call.func.attr in REFUSED_PARSE_CALLS and requires_intermixed(spec)


def bind_parser(
    stmt: ast.Assign | ast.AnnAssign,
    env: dict[str, tuple[ParserSpec, bool]],
    bound: tuple[ParserSpec, bool] | None,
) -> None:
    """Point the assigned names at a parser, or forget them when it is none."""
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    for target in targets:
        if isinstance(target, ast.Name):
            env.pop(target.id, None)
            if bound is not None:
                env[target.id] = bound


def analyze_parser_scope(
    scope: ast.Module | ast.FunctionDef | ast.AsyncFunctionDef,
    path: str,
    imports: ArgparseImports,
    helpers: dict[str, ParserSpec],
    outer: dict[str, tuple[ParserSpec, bool]],
) -> tuple[list[str], ParserSpec | None]:
    """Scan one scope for Rule 3 violations and any returned parser.

    For the module scope, outer receives the module-level parsers; a function
    scope reads them from there.
    """
    env = inherited_parsers(scope, outer)
    findings: list[str] = []
    returned: ParserSpec | None = None
    for stmt in scope_simple_statements(scope):
        findings.extend(
            f"{path}:{call.lineno}: parser.{call.func.attr}() with mixed options and "
            f"positionals {REFUSED_PARSE_CALLS[call.func.attr]}; "
            "use parse_mixed_args() from scripts/cli_args.py"
            for call in stmt_calls_postorder(stmt)
            if parse_args_finding(call, env, helpers, imports)
            and isinstance(call.func, ast.Attribute)
        )
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.Return)):
            continue
        if stmt.value is None:
            continue
        value = resolve_parser_expr(stmt.value, env, helpers, imports)
        if not isinstance(stmt, ast.Return):
            bind_parser(stmt, env, value)
        elif value is not None:
            returned = value[0].clone()
    return findings, returned


def intermixed_violations(tree: ast.Module, path: str) -> list[str]:
    """Rule 3: report parsers needing parse_mixed_args() across module scopes."""
    imports = collect_argparse_imports(tree)
    if not imports.modules and not imports.parsers:
        return []
    top_funcs = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    helpers: dict[str, ParserSpec] = {}
    # Each pass resolves at least one more link of a helper chain, or nothing changes.
    for _ in range(len(top_funcs) + 1):
        before = dict(helpers)
        outer: dict[str, tuple[ParserSpec, bool]] = {}
        analyze_parser_scope(tree, path, imports, helpers, outer)
        for func in top_funcs:
            _, returned = analyze_parser_scope(func, path, imports, helpers, outer)
            if returned is not None:
                helpers[func.name] = returned
        if helpers == before:
            break
    scopes: list[ast.Module | ast.FunctionDef | ast.AsyncFunctionDef] = [
        tree,
        *[
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ],
    ]
    findings: list[str] = []
    outer = {}
    for scope in scopes:
        scope_findings, _ = analyze_parser_scope(scope, path, imports, helpers, outer)
        findings.extend(scope_findings)
    return findings


def check_source_content(
    source_bytes: bytes,
    display_path: str,
) -> list[str]:
    """Check Python source bytes for hand-parsed or non-intermixed command-line argv."""
    if display_path in EXCEPTIONS:
        return []
    if len(source_bytes) > MAX_SOURCE_BYTES:
        return [f"{display_path}:1: source larger than {MAX_SOURCE_BYTES} bytes, not scanned"]
    try:
        tree = ast.parse(source_bytes, filename=display_path)
    except SyntaxError as exc:
        return [f"{display_path}:{exc.lineno or 1}: syntax error during parse: {exc.msg}"]
    except (ValueError, UnicodeDecodeError) as exc:
        # Python < 3.12 raises ValueError for a null byte; report the file instead of aborting.
        return [f"{display_path}:1: cannot decode source: {exc}"]

    imports_argparse = imports_argparse_module(tree)
    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent
    cli_scope, has_cli = cli_scope_of(tree)
    aliases = argv_aliases(tree)

    violations: list[str] = []
    for node in ast.walk(tree):
        if is_sys_argv(node):
            finding = sys_argv_violation(node, parent_map, display_path)
            if finding:
                violations.append(finding)
        # Rule 2: hand-parsed argv in a command-line module without argparse,
        # or inside main()/parse_args() anywhere.
        if (has_cli and not imports_argparse) or id(node) in cli_scope:
            violations.extend(argv_violations(node, display_path, aliases))
    violations.extend(intermixed_violations(tree, display_path))
    violations.sort()
    return violations


def check_file(path: pathlib.Path, repo_root: pathlib.Path | None = None) -> list[str]:
    """Check a single Python file on disk."""
    try:
        source_bytes = path.read_bytes()
    except OSError as exc:
        return [f"{path}:1: cannot read file: {exc}"]
    try:
        if repo_root and path.is_relative_to(repo_root):
            display_path = path.relative_to(repo_root).as_posix()
        else:
            display_path = str(path)
    except (ValueError, AttributeError):
        display_path = str(path)
    return check_source_content(source_bytes, display_path)


class GitListError(RuntimeError):
    """git ls-files could not list the tracked Python files."""


def get_tracked_python_files(repo_root: pathlib.Path, git: str) -> list[pathlib.Path]:
    """Retrieve git-tracked Python files via git ls-files; raise GitListError on failure."""
    try:
        proc = subprocess.run(  # nosec B603 - fixed git argv; list argv, no shell  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit - argv is the resolved git binary plus constants, no shell, explicit deadline
            [git, "ls-files", "-z", "*.py"],
            cwd=repo_root,
            capture_output=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitListError(f"git ls-files failed: {exc}") from exc
    try:
        names = proc.stdout.decode("utf-8").split("\0")
    except UnicodeDecodeError as exc:
        raise GitListError(f"git ls-files output is not UTF-8: {exc}") from exc
    return [repo_root / name for name in names if name]


def mirror_cli_failure(repo_root: pathlib.Path) -> str | None:
    """Run check-mirror-contract.py --list; return why it failed the #496 regression, else None."""
    mirror_script = repo_root / "scripts" / "check-mirror-contract.py"
    if not mirror_script.is_file():
        return f"{mirror_script} is missing; the --list regression cannot run"
    python = sys.executable
    if not python or not pathlib.Path(python).is_file():
        return f"interpreter path {python!r} is not a file"
    try:
        proc = subprocess.run(  # nosec B603 - fixed python argv, no shell, explicit deadline  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit - argv is sys.executable plus the checked mirror script and constants, no shell, explicit deadline
            [python, "-I", str(mirror_script), "--list"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not run {mirror_script}: {exc}"
    if proc.returncode != 2:
        return f"expected exit 2, got {proc.returncode}"
    if "Traceback" in proc.stderr:
        return f"unexpected Traceback in stderr: {proc.stderr}"
    return None


def mixed_args_failures() -> list[str]:
    """Parse planted command lines with the shared helper; return what went wrong."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--opt", action="store_true")
    parser.add_argument("files", nargs="*")
    cases: tuple[tuple[list[str], bool, list[str]], ...] = (
        (["a", "--opt", "b"], True, ["a", "b"]),
        (["--", "--opt"], False, ["--opt"]),
        (["--", "a", "--opt"], False, ["a", "--opt"]),
        (["--opt", "--", "--opt"], True, ["--opt"]),
        (["a", "--opt", "--", "b"], True, ["a", "b"]),
        (["a", "--opt", "b", "--", "--opt", "--"], True, ["a", "b", "--opt", "--"]),
        ([], False, []),
    )
    failures: list[str] = []
    for words, opt, files in cases:
        got = parse_mixed_args(parser, words)
        if (got.opt, got.files) != (opt, files):
            failures.append(f"parse_mixed_args({words}): got {got}")
    plus = argparse.ArgumentParser(prefix_chars="+")
    plus.add_argument("+opt", action="store_true")
    plus.add_argument("files", nargs="*")
    for word in ("+opt", "--"):
        got = parse_mixed_args(plus, ["--", word])
        if (got.opt, got.files) != (False, [word]):
            failures.append(f"parse_mixed_args with prefix '+', {word}: got {got}")
    return failures + marked_failures()


def marked_failures() -> list[str]:
    """Check how the shared helper keeps each word after `--` a file."""
    parser = argparse.ArgumentParser(prog="p")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("size", type=int)
    parser.add_argument("name", choices=["--self-test"])
    failures: list[str] = []
    got = parse_mixed_args(parser, ["--", "4", "--self-test"])
    if (got.self_test, got.size, got.name) != (False, 4, "--self-test"):
        failures.append(f"parse_mixed_args with a type and choices: got {got}")
    # Python 3.12.14 and newer keep these words files, so check what they are given.
    with mock.patch.object(parser, "parse_intermixed_args") as intermixed:
        parse_mixed_args(parser, ["--", "--", "--self-test", "in.h"])
    words = intermixed.call_args.args[0]
    if words[0] != "--" or any(word.startswith("-") for word in words[1:]):
        failures.append(f"parse_mixed_args: {words} has an option after --")
    # Three files where two fit: a usage error in the words that the user gave.
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors):
            got = parse_mixed_args(parser, ["--", "4", "--self-test", "--self-test"])
        failures.append(f"parse_mixed_args with a file too many: got {got}")
    except SystemExit:
        text = errors.getvalue()
        if "arguments: --self-test\n" not in text or parser.error.__name__ != "error":
            failures.append(f"parse_mixed_args with a file too many: printed {text!r}")
    return failures


def run_self_test(repo_root: pathlib.Path | None = None) -> int:
    """Run self-test suite covering planted cases and report outcome."""
    failures = 0
    cases = [(name, src.encode("utf-8"), want) for name, src, want in SELF_TEST_CASES]
    cases += [(name, raw, 1) for name, raw in SELF_TEST_BYTES_CASES]
    for name, source, expect_violations in cases:
        violations = check_source_content(source, f"<self-test:{name}>")
        if len(violations) != expect_violations:
            print(
                f"FAIL self-test '{name}': expected {expect_violations} violations, got {len(violations)}: {violations}",
                file=sys.stderr,
            )
            failures += 1

    if repo_root is None:
        repo_root = pathlib.Path(__file__).resolve().parent.parent
    failure = mirror_cli_failure(repo_root)
    if failure:
        print(f"FAIL self-test 'mirror_contract_cli': {failure}", file=sys.stderr)
        failures += 1

    for failure in mixed_args_failures():
        print(f"FAIL self-test 'mixed_args': {failure}", file=sys.stderr)
        failures += 1

    if failures:
        print(f"python-argv self-test: {failures} failures", file=sys.stderr)
        return 1

    print(
        f"python-argv self-test: {len(cases)} synthetic cases + mirror-contract CLI ok"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and check python files or run self-test."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run self-test on planted cases",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=pathlib.Path,
        help="Optional Python files to check (defaults to git-tracked *.py)",
    )
    args = parse_mixed_args(parser, argv)

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    if args.self_test:
        return run_self_test(repo_root)

    if args.paths:
        files = args.paths
    else:
        git = shutil.which("git")
        if git is None or not pathlib.Path(git).is_file():
            print(
                "python-argv: git not on PATH; pass files or use --self-test",
                file=sys.stderr,
            )
            return 2
        try:
            files = get_tracked_python_files(repo_root, git)
        except GitListError as exc:
            print(f"python-argv: {exc}", file=sys.stderr)
            return 2

    all_violations: list[str] = []
    for file_path in files:
        violations = check_file(file_path, repo_root)
        all_violations.extend(violations)

    if all_violations:
        for violation in all_violations:
            print(violation)
        return 1

    print(f"python-argv: {len(files)} files ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
