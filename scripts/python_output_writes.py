# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Decide whether Python source writes a named step output.

Used by scripts/step_output_writes.py. It starts at each place where text is
written to the output file and follows that text back to its literals:

- `X.write(TEXT)`, `X.writelines(LINES)` and `print(TEXT, file=X)`, where X is
  the file named by the environment variable GITHUB_OUTPUT, opened to write;
- `X.write_text(TEXT)`, where X is the path in that variable;
- `print(TEXT)` and `sys.stdout.write(TEXT)`, when the step redirects standard
  output to the file.

X, TEXT and LINES are followed through assignments, `with`, loops, `if`
expressions, lists, dictionaries, f-strings, `+`, `join` and the functions of
the same file. A string found elsewhere is no evidence, so it does not count.

Limits: the order of assignments is not known, so each value that a variable
gets in its function counts. Inside a `with` or `for` that sets the variable,
only that value and those set in its body count. A parameter holds what every
call of its function gives it. Text added with `+=` counts as the start of a
line. Attributes such as `self.x`, the fields of `%` and `format()`, a key built
from more than one string before it is used, and calls into other modules are
not followed: an output that needs them is reported as missing.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
import re
import textwrap

from output_keys import LINE_START, has_key

# The part of a value that is wanted, outermost first: an element by its index or
# key, any element or key (EACH), or any value of a dictionary (VALUE).
Path = tuple[object, ...]
Item = tuple[ast.AST, Path]
# What calls do to a text, innermost first: `("lstrip", CHARACTERS)`, where None
# stands for blanks, or `("dedent", None)`.
Changes = tuple[tuple[str, "str | None"], ...]
EACH = ("each",)
VALUE = ("value",)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
SCOPES = (*FUNCTIONS, *COMPREHENSIONS, ast.Module)
BINDERS = (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor)
# Calls that give their only argument, or the text they are called on, back:
# its elements in some order, its letters in another case, or its bytes.
SAME_ARGUMENT = frozenset(
    "str list tuple set iter sorted reversed dedent Path fspath".split()
)
SAME_OBJECT = frozenset("strip lstrip rstrip encode lower upper format".split())
STRIPS = frozenset({"strip", "lstrip", "rstrip"})
KEY_CHARACTER_RE = re.compile(r"[\w.<=-]")
OPEN_MODULES = frozenset({"io", "codecs", "builtins"})
OUTPUT_VARIABLE = "GITHUB_OUTPUT"
# More steps or longer paths than this end the search: the output is reported.
STEPS_MAX = 20000
PATH_MAX = 6
CHANGES_MAX = 8
MASK = "\0"


@dataclass
class Binding:
    """One value that a name gets, and the statement or call that gives it."""

    owner: ast.AST
    item: Item


def last_name(node: ast.AST) -> str:
    """Return `c` for `a.b.c` and for `c`, "" for any other expression."""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def call_name(node: ast.AST) -> str:
    """Return the last name of a called function: `write` for `f.write()`."""
    return last_name(node.func) if isinstance(node, ast.Call) else ""


def keyword(node: ast.Call, name: str) -> ast.expr | None:
    """Return the value of one keyword argument of a call."""
    return next((k.value for k in node.keywords if k.arg == name), None)


def text_of(node: ast.AST | None) -> str | None:
    """Return the text of a literal string, bytes or number, else None."""
    value = node.value if isinstance(node, ast.Constant) else None
    if isinstance(value, bytes):
        return value.decode("latin-1")
    return str(value) if isinstance(value, (str, int, float)) else None


def as_list(node: ast.expr) -> ast.List:
    """Return a list with one element."""
    return ast.List(elts=[node], ctx=ast.Load())


def parameter_values(function: ast.AST, call: ast.Call) -> dict[str, ast.expr]:
    """Return what a call gives to each parameter, defaults included."""
    args: ast.arguments = getattr(function, "args")
    places = [*args.posonlyargs, *args.args]
    last = places[len(places) - len(args.defaults) :]
    found = {place.arg: value for place, value in zip(last, args.defaults)}
    for place, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is not None:
            found[place.arg] = default
    for place, value in zip(places, call.args):
        if isinstance(value, ast.Starred):
            break
        found[place.arg] = value
    named = {k.arg: k.value for k in call.keywords if k.arg}
    found.update(named)
    if args.vararg:
        found[args.vararg.arg] = ast.List(elts=rest_of(call, places), ctx=ast.Load())
    if args.kwarg:
        taken = {place.arg for place in [*args.args, *args.kwonlyargs]}
        extra = {k: value for k, value in named.items() if k not in taken}
        keys: list[ast.expr | None] = [ast.Constant(key) for key in extra]
        found[args.kwarg.arg] = ast.Dict(keys=keys, values=[*extra.values()])
    return found


def rest_of(call: ast.Call, places: list[ast.arg]) -> list[ast.expr]:
    """Return the arguments of a call that its named PLACES do not take."""
    stars = [i for i, arg in enumerate(call.args) if isinstance(arg, ast.Starred)]
    return call.args[min([len(places), *stars]) :]


def outer_parts(node: ast.AST) -> list[ast.AST]:
    """Return the children of NODE that Python runs outside the scope NODE opens."""
    if isinstance(node, ast.arguments):
        return [*node.defaults, *(value for value in node.kw_defaults if value)]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return [*node.decorator_list]
    return []


class Program:
    """The names, functions and nesting of one source file."""

    def __init__(self, tree: ast.Module) -> None:
        """Record the parent and scope of each node, then what each name gets."""
        self.tree = tree
        self.parents: dict[ast.AST, ast.AST] = {}
        self.scopes: dict[ast.AST, ast.AST] = {tree: tree}
        self.functions: dict[str, list[ast.AST]] = {}
        self.results: dict[ast.AST, list[Item]] = {}
        self.bindings: dict[tuple[ast.AST, str], list[Binding]] = {}
        self.homes: dict[tuple[ast.AST, str], ast.AST] = {}
        self.nodes: list[ast.AST] = [tree]
        for node in self.nodes:  # grows: parents come before their children
            inner = node if isinstance(node, SCOPES) else self.scopes[node]
            outer = outer_parts(node)
            if isinstance(node, ast.comprehension) and self._is_first_loop(node):
                outer = [node.iter]
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr_context):
                    continue  # one shared object for every name
                self.parents[child] = node
                self.scopes[child] = self.scopes[inner] if child in outer else inner
                self.nodes.append(child)
        for node in self.nodes:
            self._declare(node)
        for node in self.nodes:
            self._bind_statement(node)
            if isinstance(node, ast.Call):
                self._bind_call(node)

    def _is_first_loop(self, node: ast.comprehension) -> bool:
        """True for the first `for` of a comprehension: its list is read outside."""
        return getattr(self.parents[node], "generators")[0] is node

    def _declare(self, node: ast.AST) -> None:
        """Record functions with their parameters and results, and shared names."""
        scope = self.scopes[node]
        if isinstance(node, ast.Global):
            self.homes.update({(scope, name): self.tree for name in node.names})
        elif isinstance(node, ast.Nonlocal):
            outer = self.scopes[scope]
            self.homes.update({(scope, name): outer for name in node.names})
        elif isinstance(node, ast.arg):
            self.bindings.setdefault((scope, node.arg), [])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.functions.setdefault(node.name, []).append(node)
        elif isinstance(node, ast.Return) and node.value:
            self.results.setdefault(scope, []).append((node.value, ()))
        elif isinstance(node, ast.Yield) and node.value:
            self.results.setdefault(scope, []).append((as_list(node.value), ()))

    def _bind(self, owner: ast.AST, target: ast.AST, value: Item) -> None:
        """Give TARGET a value; each name of an unpacked target gets its element."""
        todo = [(target, value)]
        for _ in range(STEPS_MAX):
            if not todo:
                break
            goal, (node, path) = todo.pop()
            if isinstance(goal, (ast.Tuple, ast.List)):
                todo += [(e, (node, (*path, i))) for i, e in enumerate(goal.elts)]
            elif (
                isinstance(goal, ast.Subscript)
                and isinstance(node, ast.expr)
                and not path
            ):
                entry = ast.Dict(keys=[goal.slice], values=[node])
                todo.append((goal.value, (entry, ())))
            elif isinstance(goal, ast.Name):
                key = (self._home(goal), goal.id)
                item = Binding(owner, (node, path))
                self.bindings.setdefault(key, []).append(item)

    def _home(self, name: ast.Name) -> ast.AST:
        """Return the scope in which an assignment to NAME takes effect."""
        scope = self.scopes[name]
        if isinstance(self.parents.get(name), ast.NamedExpr):
            for _ in self.nodes:
                if not isinstance(scope, COMPREHENSIONS):
                    break
                scope = self.scopes[scope]
        return self.homes.get((scope, name.id), scope)

    def _bind_statement(self, node: ast.AST) -> None:
        """Record the names that an assignment, loop or `with` sets."""
        if isinstance(node, ast.Assign):
            for target in node.targets:
                self._bind(node, target, (node.value, ()))
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
            if node.value is not None:
                self._bind(node, node.target, (node.value, ()))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            self._bind(node, node.target, (node.iter, (EACH,)))
        elif isinstance(node, ast.withitem) and node.optional_vars:
            owner = self.parents[node]
            self._bind(owner, node.optional_vars, (node.context_expr, ()))

    def _bind_call(self, node: ast.Call) -> None:
        """Record what a call adds to a list, or gives to a parameter."""
        name = call_name(node)
        if isinstance(node.func, ast.Attribute) and node.args:
            if name in ("append", "add", "insert"):
                self._bind(node, node.func.value, (as_list(node.args[-1]), ()))
            elif name in ("extend", "update"):
                self._bind(node, node.func.value, (node.args[0], ()))
        for function in self.called(node):
            for place, value in parameter_values(function, node).items():
                found = self.bindings.get((function, place))
                if found is not None:
                    found.append(Binding(node, (value, ())))

    def called(self, node: ast.Call) -> list[ast.AST]:
        """Return the functions of this file that a plain call can run."""
        if not isinstance(node.func, ast.Name):
            return []
        return self.functions.get(node.func.id, [])

    def values_of(self, name: ast.Name) -> list[Item]:
        """Return what NAME can hold where it is read."""
        scope = self.scopes[name]
        for _ in self.nodes:
            if (scope, name.id) in self.bindings or scope is self.tree:
                break
            scope = self.scopes[scope]
        found = self.bindings.get((scope, name.id), [])
        owners = {binding.owner for binding in found}
        around = [n for n in self.around(name) if isinstance(n, BINDERS)]
        binder = next((node for node in around if node in owners), None)
        return [
            binding.item
            for binding in found
            if binder in (None, binding.owner) or binder in self.around(binding.owner)
        ]

    def around(self, node: ast.AST) -> list[ast.AST]:
        """Return the nodes that hold NODE, the innermost first."""
        found: list[ast.AST] = []
        for _ in self.nodes:
            if node not in self.parents:
                break
            node = self.parents[node]
            found.append(node)
        return found


def dictionary_part(node: ast.Dict, step: object, rest: Path) -> list[Item]:
    """Return the keys (EACH) of a dictionary, or the values that STEP can name."""
    found: list[Item] = []
    for key, value in zip(node.keys, node.values):
        if key is None:  # `**value`
            found.append((value, (step, *rest)))
        elif step == EACH:
            found.append((key, rest))
        elif step == VALUE or not isinstance(key, ast.Constant) or key.value == step:
            found.append((value, rest))
    return found


def element(node: ast.AST, path: Path) -> list[Item]:
    """Return the parts of a list, tuple, set or dictionary that PATH names."""
    if not path:
        return []
    first, rest = path[0], path[1:]
    if isinstance(node, ast.Dict):
        return dictionary_part(node, first, rest)
    if isinstance(node, ast.DictComp):
        return [(node.key if first == EACH else node.value, rest)]
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return [(node.elt, rest)]
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return []
    parts = node.elts
    stars = [part.value for part in parts if isinstance(part, ast.Starred)]
    if not stars and isinstance(first, int):
        parts = parts[first:][:1]
    plain = [part for part in parts if not isinstance(part, ast.Starred)]
    return [(p, rest) for p in plain] + [(p, (EACH, *rest)) for p in stars]


def pair_call(node: ast.Call, path: Path) -> list[Item]:
    """Follow the elements of `items`, `keys`, `values`, `enumerate` and `zip`."""
    if path[:1] != (EACH,):
        return []
    name, rest = call_name(node), path[1:]
    if isinstance(node.func, ast.Attribute):
        steps = {"keys": EACH, "values": VALUE}
        if name == "items" and rest:
            steps, rest = {"items": EACH if rest[0] == 0 else VALUE}, rest[1:]
        return [(node.func.value, (steps[name], *rest))] if name in steps else []
    if name == "enumerate" and node.args and rest[:1] == (1,):
        return [(node.args[0], (EACH, *rest[1:]))]
    if name == "zip" and rest and isinstance(rest[0], int):
        return [(arg, (EACH, *rest[1:])) for arg in node.args[rest[0] :][:1]]
    return []


def follow_call(program: Program, node: ast.Call, path: Path) -> list[Item]:
    """Return where the result of a call comes from."""
    functions = program.called(node)
    if functions:
        found = [item for f in functions for item in program.results.get(f, [])]
        return [(value, (*inner, *path)) for value, inner in found]
    name = call_name(node)
    if name in STRIPS and node.args:
        characters = text_of(node.args[0])
        if characters is None or KEY_CHARACTER_RE.search(characters):
            return []  # it can take a part of the key away
    if name in SAME_OBJECT and isinstance(node.func, ast.Attribute):
        return [(node.func.value, path)]
    if name in SAME_ARGUMENT and len(node.args) == 1:
        return [(node.args[0], path)]
    return pair_call(node, path)


def follow(program: Program, node: ast.AST, path: Path) -> list[Item]:
    """Return the expressions that give the PATH part of NODE its value."""
    if isinstance(node, ast.Name):
        return [(value, (*inner, *path)) for value, inner in program.values_of(node)]
    if isinstance(node, ast.IfExp):
        return [(node.body, path), (node.orelse, path)]
    if isinstance(node, ast.BoolOp):
        return [(value, path) for value in node.values]
    if isinstance(node, ast.NamedExpr):
        return [(node.value, path)]
    if isinstance(node, ast.Subscript):
        index = node.slice.value if isinstance(node.slice, ast.Constant) else None
        step = index if type(index) in (int, str) else VALUE
        return [(node.value, (step, *path))]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and path:
        return [(node.left, path), (node.right, path)]
    if isinstance(node, ast.Call):
        return follow_call(program, node, path)
    return element(node, path)


def join_elements(node: ast.AST) -> list[ast.expr] | None:
    """Return the parts of `", ".join([a, b])`: a, the separator, b; else None."""
    if call_name(node) != "join" or not isinstance(node, ast.Call):
        return None
    between, given = getattr(node.func, "value", None), node.args[:1]
    if text_of(between) is None or not given:
        return None
    if not isinstance(given[0], (ast.List, ast.Tuple)):
        return None
    elements = given[0].elts
    if any(isinstance(element, ast.Starred) for element in elements):
        return None
    return [part for element in elements for part in (between, element)][1:]


def joined_parts(node: ast.AST) -> list[ast.AST]:
    """Return the parts of a text made with `+`, `join` or an f-string, in order."""
    todo, found = [node], []
    for _ in range(STEPS_MAX):
        if not todo:
            break
        part = todo.pop()
        if isinstance(part, ast.BinOp) and isinstance(part.op, ast.Add):
            todo += [part.right, part.left]
        elif (elements := join_elements(part)) is not None:
            todo += reversed(elements)
        elif isinstance(part, ast.JoinedStr):
            todo += reversed(part.values)
        elif isinstance(part, ast.FormattedValue) and not part.format_spec:
            # 114 is `!r` and 97 is `!a`: both add quotes.
            found.append(part if part.conversion in (114, 97) else part.value)
        else:
            found.append(part)
    return found


def line_text(node: ast.AST) -> tuple[str, list[ast.AST], list[ast.AST]]:
    """Return a text with `${p0}`, `${p1}` for its unknown parts, those, and some.

    The last list has the parts that stand at the start of a line.
    """
    text = ""
    parts: list[ast.AST] = []
    starts: list[ast.AST] = []
    for part in joined_parts(node):
        literal = text_of(part)
        if literal is not None:
            text += literal.replace("$", MASK)
            continue
        if not text or text.endswith("\n"):
            starts.append(part)
        text += f"${{p{len(parts)}}}"
        parts.append(part)
    return text, parts, starts


def is_joined(node: ast.AST) -> bool:
    """True for an f-string, for `a + b` and for `", ".join([a, b])`."""
    adds = isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
    return adds or isinstance(node, ast.JoinedStr) or join_elements(node) is not None


def follow_text(program: Program, node: ast.AST, path: Path) -> list[Item]:
    """Like `follow`, for text that must start a line."""
    if path:
        return follow(program, node, path)
    if is_joined(node):
        return [(part, ()) for part in line_text(node)[2]]
    if isinstance(node, ast.Starred):
        return [(node.value, (EACH,))]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return [(node.left, ())]
    if call_name(node) == "join" and isinstance(node, ast.Call) and node.args:
        between = text_of(getattr(node.func, "value", None))
        if between is not None and (not between or between.endswith("\n")):
            return [(node.args[0], (EACH,))]
        return []
    return follow(program, node, path)


def follow_later_lines(program: Program, node: ast.AST, path: Path) -> list[Item]:
    """Like `follow_text`, for text that can stand anywhere in a line."""
    if not path and is_joined(node):
        return [(part, ()) for part in line_text(node)[1]]
    if not path and call_name(node) == "join" and isinstance(node, ast.Call):
        return [(arg, (EACH,)) for arg in node.args[:1]]
    return follow_text(program, node, path)


def is_split(node: ast.AST) -> bool:
    """True when `follow_text` goes on with single parts of a text."""
    return is_joined(node) or isinstance(node, ast.Starred) or call_name(node) == "join"


def is_filled(node: ast.AST) -> bool:
    """True for `"…{}…".format(x)` and `"…%s…" % x`, whose fields are not worked out."""
    fills = isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod)
    return fills or call_name(node) == "format"


def changes_inside(node: ast.AST, changes: Changes) -> Changes:
    """Return what happens to the texts that NODE is made from.

    CHANGES is what happens to NODE. It says nothing about one part of a text: only
    the first part loses its blanks to `strip()`, and `dedent()` compares all lines.
    """
    if is_split(node):
        return ()
    if is_filled(node):
        # A value can hold more lines, and `{` or `%` can be the start of a field.
        return tuple(
            (name, characters)
            for name, characters in changes
            if name == "lstrip" and not set(characters or "") & set("{%")
        )
    name = call_name(node)
    change: tuple[str, str | None] = ("dedent", None)
    if name in ("strip", "lstrip") and isinstance(node, ast.Call):
        characters = text_of(node.args[0]) if node.args else None
        change = ("lstrip", characters and characters.replace("$", MASK))
    elif name != "dedent":
        return changes
    # The same call twice does what one does; so a loop with `x = x.strip()` ends.
    return changes if changes[:1] == (change,) else (change, *changes)


def changed_sources(
    program: Program,
    start: list[Item],
    step: Callable[[Program, ast.AST, Path], list[Item]] = follow,
) -> list[tuple[ast.AST, Changes]]:
    """Return every expression whose whole value START can be, START included.

    Each comes with the changes that calls make to it on the way to START.
    """
    found: list[tuple[ast.AST, Path, Changes]] = [(*item, ()) for item in start]
    seen = {(id(node), path, changes) for node, path, changes in found}
    for at in range(STEPS_MAX):
        if at >= len(found):
            return [(node, changes) for node, path, changes in found if not path]
        outer, wanted, after = found[at]
        changes = after if wanted else changes_inside(outer, after)
        for node, path in step(program, outer, wanted):
            key = (id(node), path, changes)
            fits = len(path) <= PATH_MAX and len(changes) <= CHANGES_MAX
            if key not in seen and fits:
                seen.add(key)
                found.append((node, path, changes))
    return []


def sources(program: Program, start: list[Item]) -> list[ast.AST]:
    """Return every expression whose whole value START can be, START included."""
    return [node for node, _ in changed_sources(program, start)]


def is_environment(program: Program, node: ast.AST) -> bool:
    """True when an expression is `os.environ`."""
    found = sources(program, [(node, ())])
    return any(last_name(item) == "environ" for item in found)


def names_output(program: Program, node: ast.AST) -> bool:
    """True when an expression is the path in the variable GITHUB_OUTPUT."""
    for item in sources(program, [(node, ())]):
        if isinstance(item, ast.Subscript):
            key, holder = item.slice, item.value
        elif isinstance(item, ast.Call) and item.args:
            key, holder = item.args[0], getattr(item.func, "value", item.func)
        else:
            continue
        if text_of(key) != OUTPUT_VARIABLE:
            continue
        if call_name(item) == "getenv" or is_environment(program, holder):
            return True
    return False


def opens_output(program: Program, node: ast.AST) -> bool:
    """True for a call that opens the output file in a mode that can write."""
    if not isinstance(node, ast.Call) or call_name(node) != "open":
        return False
    given: list[ast.expr | None] = [*node.args, None, None]
    path, mode = given[0] or keyword(node, "file"), given[1]
    if isinstance(node.func, ast.Attribute):
        if last_name(node.func.value) not in OPEN_MODULES:
            path, mode = node.func.value, given[0]
    mode = mode or keyword(node, "mode")
    if path is None or mode is None:
        return False
    modes = [text_of(item) or "" for item in sources(program, [(mode, ())])]
    return any(set(m) & set("wax+") for m in modes) and names_output(program, path)


def is_stdout(program: Program, node: ast.AST) -> bool:
    """True for `sys.stdout`, and for a `stdout` that the file does not set."""
    if isinstance(node, ast.Attribute):
        streams = ("stdout", "__stdout__")
        return node.attr in streams and last_name(node.value) == "sys"
    named = isinstance(node, ast.Name) and node.id == "stdout"
    return named and not program.values_of(node)


def is_output_file(program: Program, node: ast.AST, *, redirected: bool) -> bool:
    """True when an expression is the open output file."""
    return any(
        opens_output(program, item) or (redirected and is_stdout(program, item))
        for item in sources(program, [(node, ())])
    )


def printed_text(node: ast.Call) -> list[Item]:
    """Return the text that a `print` call makes from its arguments.

    `print(*x)` gives two texts: the line that the first element starts, and one in
    which each element stands after other text.
    """
    between = text_of(keyword(node, "sep"))
    between = " " if between is None else between
    parts: list[ast.expr] = []
    found: list[Item] = []
    for arg in node.args:
        if isinstance(arg, ast.Starred) and not between.endswith("\n"):
            found.append((ast.JoinedStr(values=[ast.Constant(" "), arg]), ()))
            arg = ast.Subscript(arg.value, ast.Constant(0), ast.Load())
        parts += [arg, ast.Constant(between)]
    return [(ast.JoinedStr(values=parts[:-1]), ()), *found] if parts else []


def prints_to_output(program: Program, node: ast.Call, *, redirected: bool) -> bool:
    """True when a `print` call writes to the output file; `file=None` is stdout."""
    file = keyword(node, "file")
    if file is None:
        return redirected
    default = any(
        isinstance(item, ast.Constant) and item.value is None
        for item in sources(program, [(file, ())])
    )
    reaches = is_output_file(program, file, redirected=redirected)
    return reaches or (redirected and default)


def written_text(program: Program, node: ast.AST, *, redirected: bool) -> list[Item]:
    """Return the text that one call writes to the output file."""
    if not isinstance(node, ast.Call):
        return []
    name = call_name(node)
    if name == "print" and isinstance(node.func, ast.Name):
        reaches = prints_to_output(program, node, redirected=redirected)
        return printed_text(node) if reaches else []
    if not isinstance(node.func, ast.Attribute) or not node.args:
        return []
    target, text = node.func.value, node.args[0]
    if name == "write_text":
        return [(text, ())] if names_output(program, target) else []
    if name not in ("write", "writelines"):
        return []
    reaches = is_output_file(program, target, redirected=redirected)
    return [(text, () if name == "write" else (EACH,))] if reaches else []


def one_line_parts(program: Program, node: ast.AST, path: Path) -> list[Item] | None:
    """Return what the text of NODE is made from; None: unknown, or with a line end."""
    if call_name(node) == "format":
        return None
    if path or not (is_joined(node) or text_of(node) is not None):
        return follow(program, node, path) or None
    text, parts, _ = line_text(node)
    if "\n" in text or "\r" in text:
        return None
    return [(part, ()) for part in parts]


def holds_one_line(program: Program, node: ast.AST) -> bool:
    """True when every value that NODE can have is known and has no line end."""
    todo: list[Item] = [(node, ())]
    seen: set[tuple[int, Path]] = set()
    for _ in range(STEPS_MAX):
        if not todo:
            return True
        item, path = todo.pop()
        if (id(item), path) in seen:
            continue
        seen.add((id(item), path))
        parts = one_line_parts(program, item, path)
        if parts is None or len(path) > PATH_MAX:
            return False
        todo += parts
    return False


def change_text(text: str, changes: Changes, *, whole: bool) -> str:
    """Return TEXT after CHANGES.

    Without WHOLE a part of it can hold more lines, whose indent `dedent()` would
    compare too. They are not in TEXT, so `dedent()` takes nothing off then.
    """
    for name, characters in changes:
        if name == "lstrip":
            text = text.lstrip(characters)
        elif whole:
            text = textwrap.dedent(text)
    return text


def text_has_key(
    program: Program, node: ast.AST, name: str, changes: Changes, *, later: bool
) -> bool:
    """True when a line of one written text starts with the key NAME.

    CHANGES is what calls such as `dedent()` do to the text. With LATER the
    first line does not count: it can stand after other text.
    """
    text, parts, _ = line_text(node)
    if "=" not in text and "<<" not in text:
        return False
    values = [sources(program, [(part, ())]) for part in parts]
    whole = all(holds_one_line(program, part) for part in parts)
    text = change_text(text, changes, whole=whole)
    if later:
        text = text.partition("\n")[2]
    known = {
        f"p{at}": [value for value in map(text_of, items) if value is not None]
        for at, items in enumerate(values)
    }
    return has_key(text, name, LINE_START, known)


def python_writes(source: str, name: str, *, redirected: bool) -> bool:
    """True when Python source writes the key NAME to the output file.

    With REDIRECTED the step sends the standard output of the program there.
    """
    try:
        program = Program(ast.parse(source))
    except (SyntaxError, ValueError):
        return False
    start = [
        item
        for node in program.nodes
        for item in written_text(program, node, redirected=redirected)
    ]
    for later, step in ((False, follow_text), (True, follow_later_lines)):
        if any(
            text_has_key(program, node, name, changes, later=later)
            for node, changes in changed_sources(program, start, step)
            if is_joined(node) or text_of(node) is not None
        ):
            return True
    return False
