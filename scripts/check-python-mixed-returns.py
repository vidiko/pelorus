#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Flag value-returning Python functions with an implicit None (CodeQL py/mixed-returns).

A final match can fall through for this check even with a wildcard case, as
reported on pull request 659. Write an explicit return after the match.
A with statement can fall through only when it names contextlib.suppress; other
context managers that swallow exceptions cannot be told apart from the source.

Usage:
    python3 -I scripts/check-python-mixed-returns.py
    python3 -I scripts/check-python-mixed-returns.py [path/to/file.py ...]
    python3 -I scripts/check-python-mixed-returns.py --self-test
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
import pathlib
import sys

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
sys.dont_write_bytecode = True

from cli_args import parse_mixed_args  # noqa: E402
import tracked_python  # noqa: E402

ROOT = _SCRIPTS_DIR.parent
DESCRIPTION = (
    "Find functions that return a value on some paths and implicit None on others."
)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
NESTED_SCOPES = (*FUNCTIONS, ast.ClassDef, ast.Lambda)
LOOPS = (ast.While, ast.For, ast.AsyncFor)
TRY_NODES = (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)

REVIEWED_MATCH = """\
def role(path):
    match path:
        case ("jobs",):
            return "jobs"
        case _:
            return "data"
"""

# (name, source, expected number of functions reported)
SELF_TEST_CASES: list[tuple[str, str, int]] = [
    ("reviewed_match", REVIEWED_MATCH, 1),
    ("if_without_else", "def f(x):\n    if x: return 0\n", 1),
    (
        "handler_falls_through",
        "def f():\n    try: return work()\n    except ValueError: log()\n",
        1,
    ),
    ("bare_return", "def f(x):\n    if x: return\n    return False\n", 1),
    (
        "own_break",
        "def f(x):\n    while True:\n        if x: break\n        return 1\n",
        1,
    ),
    ("async_def", "async def f(x):\n    if x: return await work()\n", 1),
    ("inner_only", "def outer():\n    def inner(x):\n        if x: return 1\n", 1),
    ("explicit_none", REVIEWED_MATCH + "    return None\n", 0),
    ("only_none", "def f(x):\n    if x: return None\n    return\n", 0),
    ("both_branches", "def f(x):\n    if x: return 1\n    else: return 2\n", 0),
    ("raise", "def f(x):\n    if x: return 1\n    raise ValueError\n", 0),
    ("infinite_loop", "def f(x):\n    while True:\n        if x: return 1\n", 0),
    (
        "nested_break",
        "def f(xs):\n    while True:\n        for x in xs: break\n        if xs: return 1\n",
        0,
    ),
    ("finally_returns", "def f():\n    try: work()\n    finally: return 1\n", 0),
    (
        "try_else",
        "def f():\n    try: work()\n    except ValueError: raise\n    else: return 1\n",
        0,
    ),
    ("generator", "def f(x):\n    if x: return 1\n    yield x\n", 0),
    ("yield_from", "def f(x):\n    if x: return 1\n    yield from x\n", 0),
    ("nested_value", "def outer():\n    def inner(): return 1\n", 0),
    (
        "nested_yield",
        "def outer(x):\n    def inner(): yield x\n    if x: return 1\n",
        1,
    ),
    (
        "class_method",
        "def outer():\n    class C:\n        def method(self): return 1\n",
        0,
    ),
    ("lambda_yield", "def f(x):\n    g = lambda: (yield x)\n    if x: return g\n", 1),
    ("with_returns", "def f():\n    with lock: return 1\n", 0),
    ("async_with_returns", "async def f():\n    async with lock: return 1\n", 0),
    (
        "with_suppress",
        "def f(x):\n    with contextlib.suppress(ValueError):\n        return int(x)\n",
        1,
    ),
    (
        "with_suppress_second_item",
        "def f(x):\n    with lock, suppress(ValueError): return int(x)\n",
        1,
    ),
    (
        "async_with_suppress",
        "async def f(x):\n    async with suppress(ValueError): return await x\n",
        1,
    ),
    (
        "default_yield",
        "def outer(x):\n    def inner(a=(yield)): pass\n    if x: return 1\n",
        0,
    ),
    (
        "keyword_default_yield",
        "def outer(x):\n    def inner(*, a=(yield)): pass\n    if x: return 1\n",
        0,
    ),
    (
        "decorator_yield",
        "def outer(x):\n    @(yield)\n    def inner(): pass\n    if x: return 1\n",
        0,
    ),
    (
        "class_base_yield",
        "def outer(x):\n    class C((yield)): pass\n    if x: return 1\n",
        0,
    ),
    (
        "class_keyword_yield",
        "def outer(x):\n    class C(metaclass=(yield)): pass\n    if x: return 1\n",
        0,
    ),
    (
        "lambda_default_yield",
        "def outer(x):\n    g = lambda a=(yield): a\n    if x: return g\n",
        0,
    ),
    (
        "for_else_returns",
        "def f(xs):\n    for x in xs:\n        if x: return x\n    else: return 2\n",
        0,
    ),
    (
        "async_for_else_returns",
        "async def f(xs):\n    async for x in xs: return x\n    else: return 2\n",
        0,
    ),
    (
        "while_else_returns",
        "def f(xs):\n    while xs: return xs.pop()\n    else: return 2\n",
        0,
    ),
    (
        "for_break_skips_else",
        "def f(xs):\n    for x in xs:\n        if x: break\n    else: return 2\n",
        1,
    ),
    (
        "while_break_skips_else",
        "def f(xs):\n    while xs:\n        if xs.pop(): break\n    else: return 2\n",
        1,
    ),
    (
        "for_else_inner_break",
        "def f(xs):\n    for x in xs:\n        for y in x: break\n    else: return 2\n",
        0,
    ),
    ("for_without_else", "def f(xs):\n    for x in xs: return x\n", 1),
]
if hasattr(ast, "TryStar"):
    SELF_TEST_CASES.append(
        (
            "try_star",
            "def f():\n    try: return work()\n    except* ValueError: raise\n",
            0,
        )
    )


def _outer_expressions(node: ast.AST) -> list[ast.expr]:
    """Expressions of a nested scope that its enclosing function evaluates."""
    exprs: list[ast.expr | None] = list(getattr(node, "decorator_list", []))
    if isinstance(node, ast.ClassDef):
        exprs += [*node.bases, *(keyword.value for keyword in node.keywords)]
    elif isinstance(node, (*FUNCTIONS, ast.Lambda)):
        exprs += [*node.args.defaults, *node.args.kw_defaults]
    return [expr for expr in exprs if expr is not None]


def _own_nodes(
    root: ast.FunctionDef | ast.AsyncFunctionDef | ast.For | ast.AsyncFor | ast.While,
) -> Iterator[ast.AST]:
    """Walk a body parent first, stopping at nested scopes and, for breaks, inner loops."""
    pending: list[ast.AST] = list(root.body)
    for _ in range(sum(1 for _node in ast.walk(root))):
        if not pending:
            break
        node = pending.pop()
        yield node
        if isinstance(node, NESTED_SCOPES):
            pending.extend(_outer_expressions(node))
        elif isinstance(root, LOOPS) and isinstance(node, LOOPS):
            # A break in an inner loop's else still targets the outer loop.
            pending.extend(node.orelse)
        else:
            pending.extend(ast.iter_child_nodes(node))


def _try_falls_through(
    node: ast.Try | ast.TryStar, falls: dict[ast.stmt, bool]
) -> bool:
    """A terminating finally overrides both normal completion and the handlers."""
    if node.finalbody and not falls[node.finalbody[-1]]:
        return False
    return falls[(node.orelse or node.body)[-1]] or any(
        falls[handler.body[-1]] for handler in node.handlers
    )


def _loop_falls_through(
    node: ast.For | ast.AsyncFor | ast.While, falls: dict[ast.stmt, bool]
) -> bool:
    """A break skips else; without one, else decides unless the loop never ends."""
    if any(isinstance(child, ast.Break) for child in _own_nodes(node)):
        return True
    if (
        isinstance(node, ast.While)
        and isinstance(node.test, ast.Constant)
        and node.test.value
    ):
        return False
    return not node.orelse or falls[node.orelse[-1]]


def _suppresses(node: ast.With | ast.AsyncWith) -> bool:
    """Recognise suppress(...) and contextlib.suppress(...) by name."""
    calls = [
        item.context_expr.func
        for item in node.items
        if isinstance(item.context_expr, ast.Call)
    ]
    return any(
        getattr(func, "attr", getattr(func, "id", None)) == "suppress" for func in calls
    )


def _falls_through(node: ast.stmt, falls: dict[ast.stmt, bool]) -> bool:
    """Decide a block's last statement from its already evaluated child blocks."""
    if isinstance(node, (ast.Return, ast.Raise)):
        return False
    if isinstance(node, ast.If):
        return not node.orelse or falls[node.body[-1]] or falls[node.orelse[-1]]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return falls[node.body[-1]] or _suppresses(node)
    if isinstance(node, LOOPS):
        return _loop_falls_through(node, falls)
    if isinstance(node, TRY_NODES):
        return _try_falls_through(node, falls)
    # This includes match, even when its last case is a wildcard.
    return True


def _has_value(returns: list[ast.expr | None]) -> bool:
    """Exclude bare returns and literal None while retaining values such as 0 and False."""
    return any(
        value is not None
        and not (isinstance(value, ast.Constant) and value.value is None)
        for value in returns
    )


def _mixed_returns(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Check one function, excluding generators whose return sets StopIteration.value."""
    statements: list[ast.stmt] = []
    returns: list[ast.expr | None] = []
    for node in _own_nodes(func):
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return False
        if isinstance(node, ast.stmt):
            statements.append(node)
        if isinstance(node, ast.Return):
            returns.append(node.value)
    if not _has_value(returns):
        return False
    if None in returns:
        return True
    # Reverse the stack walk so each block's tail is known before its parent.
    falls: dict[ast.stmt, bool] = {}
    for stmt in reversed(statements):
        falls[stmt] = _falls_through(stmt, falls)
    return falls[func.body[-1]]


def check_source(source: bytes, display: str) -> list[str]:
    """Report each affected function at its definition, or diagnose a parse failure."""
    try:
        tree = ast.parse(source, filename=display)
    except (SyntaxError, ValueError) as exc:
        line = getattr(exc, "lineno", None) or 1
        return [f"{display}:{line}: cannot parse: {exc}"]
    return [
        f"{display}:{node.lineno}: '{node.name}' mixes value returns with implicit None "
        "(CodeQL py/mixed-returns)"
        for node in ast.walk(tree)
        if isinstance(node, FUNCTIONS) and _mixed_returns(node)
    ]


def check_files(files: list[pathlib.Path]) -> list[str]:
    """Scan all files, reporting unreadable input alongside rule findings."""
    findings: list[str] = []
    for path in files:
        display = str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path)
        try:
            source = path.read_bytes()
        except OSError as exc:
            findings.append(f"{display}:1: cannot read: {exc}")
            continue
        findings.extend(check_source(source, display))
    return findings


def run_self_test() -> int:
    """Check planted counts and ensure diagnostics cannot pass as rule findings."""
    failures: list[str] = []
    for name, source, expected in SELF_TEST_CASES:
        got = check_source(source.encode("utf-8"), name)
        if len(got) != expected or "cannot parse:" in "\n".join(got):
            failures.append(f"{name}: expected {expected} findings, got {got}")
        elif name == "inner_only" and ":2: 'inner'" not in got[0]:
            failures.append(f"{name}: expected the inner function on line 2, got {got}")
    if "cannot parse" not in "\n".join(check_source(b"def broken(\n", "syntax_error")):
        failures.append("syntax_error: missing parse diagnostic")
    if "cannot read" not in "\n".join(check_files([_SCRIPTS_DIR])):
        failures.append("unreadable: missing read diagnostic for a directory")
    for failure in failures:
        print(f"FAIL self-test {failure}", file=sys.stderr)
    if failures:
        return 1
    print(f"python-mixed-returns self-test: {len(SELF_TEST_CASES) + 2} cases ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Check named paths or tracked Python files, or run the planted cases."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--self-test", action="store_true", help="run the planted cases"
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=pathlib.Path,
        help="Python files to check (default: every tracked Python file)",
    )
    args = parse_mixed_args(parser, argv)
    if args.self_test:
        return run_self_test()
    try:
        files = args.paths or tracked_python.require_files(
            [
                p
                for p in tracked_python.tracked_files(ROOT)
                if tracked_python.is_python(p)
            ],
            "tracked Python files",
        )
    except RuntimeError as exc:
        print(f"python-mixed-returns: {exc}", file=sys.stderr)
        return 2
    findings = check_files(files)
    for finding in findings:
        print(finding)
    if findings:
        return 1
    print(f"python-mixed-returns: {len(files)} files ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
