"""The literal values a DAG file shows, for static mode (``dagwick check --static``).

A value is known when it is written in the file: a literal (what ``ast.literal_eval``
accepts), a name assigned exactly once in the file to a known value, simple arithmetic
on numbers, ``dict(key=...)``, and ``timedelta(...)`` or ``pendulum.duration(...)``
with known arguments. Anything else (an import, a function call, a name assigned twice
or changed after it is assigned) raises :class:`Unknown`. Nothing is ever run.
"""

from __future__ import annotations

import ast
import operator
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

MISSING: Any = object()  # an argument the file doesn't pass
DEPTH = 20  # how many names deep a value is followed

# Methods that change the object they are called on: a name used with them isn't a
# constant even if it is assigned once (``default_args.update(...)``).
MUTATING = frozenset(
    {
        "update",
        "setdefault",
        "pop",
        "popitem",
        "clear",
        "append",
        "extend",
        "insert",
        "remove",
        "add",
        "discard",
        "__setitem__",
        "__delitem__",
    }
)
_ARITHMETIC: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_TIMEDELTA_ARGS = ("days", "seconds", "microseconds", "milliseconds", "minutes", "hours", "weeks")


class Unknown(Exception):
    """The file doesn't show this value."""


def callee(call: ast.Call) -> str:
    """The name a call calls: ``f`` for ``f()`` and ``m.f()``."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _bound(target: ast.AST) -> list[str]:
    return [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]


def _base_name(node: ast.AST) -> str | None:
    """``x`` for ``x``, ``x[...]`` and ``x.attr``."""
    while isinstance(node, (ast.Subscript, ast.Attribute)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


class Names:
    """Names bound exactly once in the file (in any scope), and what they are bound to.

    Every way of binding a name counts: assignments, loops, ``with ... as``, imports,
    function parameters, ``def`` and ``class``. A name that is changed after it is
    assigned (``x[k] = v``, ``x.update(...)``, ``x += ...``) isn't a constant.
    """

    def __init__(self, tree: ast.Module) -> None:
        counts: Counter[str] = Counter()
        changed: set[str] = set()  # changed in place: x[k] = v, x.attr = v, x.update(...)
        rebound: set[str] = set()  # bound again: x += v, del x, global x
        values: dict[str, ast.expr] = {}
        for node in ast.walk(tree):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
                if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    values[node.targets[0].id] = node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
                if isinstance(node.target, ast.Name):
                    values[node.target.id] = node.value
            elif isinstance(node, (ast.AugAssign, ast.Delete)):
                for target in node.targets if isinstance(node, ast.Delete) else [node.target]:
                    name = _base_name(target)
                    if name:
                        (rebound if isinstance(target, ast.Name) else changed).add(name)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension, ast.NamedExpr)):
                targets = [node.target]
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                targets = [i.optional_vars for i in node.items if i.optional_vars is not None]
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                counts[node.name] += 1
            elif isinstance(node, ast.arg):
                counts[node.arg] += 1
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    counts[(alias.asname or alias.name).split(".")[0]] += 1
            elif isinstance(node, ast.ExceptHandler) and node.name:
                counts[node.name] += 1
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                rebound.update(node.names)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                counts[node.name] += 1
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in MUTATING
            ):
                name = _base_name(node.func.value)
                if name:
                    changed.add(name)
            for target in targets:
                if isinstance(target, (ast.Subscript, ast.Attribute)):
                    name = _base_name(target)
                    if name:
                        changed.add(name)
                else:
                    counts.update(_bound(target))
        self.bindings = {
            name: value
            for name, value in values.items()
            if counts[name] == 1 and name not in rebound
        }
        self.values = {k: v for k, v in self.bindings.items() if k not in changed}
        self.counts = counts

    def value(self, name: str) -> ast.expr | None:
        """What ``name`` is assigned, if it is assigned once and never changed."""
        return self.values.get(name)

    def bound(self, name: str) -> ast.expr | None:
        """What ``name`` is assigned, if it is assigned once: the same object, though its
        attributes may change (``t1.doc_md = ...`` leaves ``t1`` the same task)."""
        return self.bindings.get(name)


def is_duration_call(call: ast.Call) -> bool:
    name = callee(call)
    if name == "timedelta":
        return True
    func = call.func
    return name == "duration" and (
        isinstance(func, ast.Name)
        or (isinstance(func, ast.Attribute) and _base_name(func) == "pendulum")
    )


@dataclass(frozen=True)
class Entries:
    """The keys of a dict the file writes (``default_args``), and the value of each."""

    items: dict[Any, ast.expr]
    open: bool  # a ``**spread`` may add keys that aren't written

    def get(self, key: str) -> ast.expr:
        """The value written for ``key``; MISSING if the dict has no such key."""
        if key in self.items:
            return self.items[key]
        if self.open:
            raise Unknown(key)
        return MISSING


class Evaluator:
    """Evaluates expressions in one file from what the file shows; raises Unknown."""

    def __init__(self, tree: ast.Module) -> None:
        self.names = Names(tree)
        self.docstring = ast.get_docstring(tree, clean=False)

    def resolve(self, node: ast.AST, depth: int = 0) -> ast.AST:
        """Follow names assigned once to what they are assigned."""
        while isinstance(node, ast.Name) and depth < DEPTH:
            value = self.names.value(node.id)
            if value is None:
                return node
            node, depth = value, depth + 1
        return node

    def literal(self, node: ast.AST | None, depth: int = 0) -> Any:
        """The value of ``node``, or Unknown."""
        if node is None or depth > DEPTH:
            raise Unknown("too deep")
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id == "__doc__":
                return self.docstring
            value = self.names.value(node.id)
            if value is None:
                raise Unknown(node.id)
            return self.literal(value, depth + 1)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            if any(isinstance(e, ast.Starred) for e in node.elts):
                raise Unknown("*spread")
            items = [self.literal(e, depth + 1) for e in node.elts]
            if isinstance(node, ast.Tuple):
                return tuple(items)
            return set(items) if isinstance(node, ast.Set) else items
        if isinstance(node, ast.Dict) or (isinstance(node, ast.Call) and callee(node) == "dict"):
            entries = self.entries(node, depth)
            if entries.open:
                raise Unknown("**spread")
            return {k: self.literal(v, depth + 1) for k, v in entries.items.items()}
        if isinstance(node, ast.UnaryOp):
            value = self.literal(node.operand, depth + 1)
            if isinstance(node.op, ast.Not):
                return not value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return -value if isinstance(node.op, ast.USub) else +value
            raise Unknown("unary")
        if isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
            left = self.literal(node.left, depth + 1)
            right = self.literal(node.right, depth + 1)
            numbers = (int, float, timedelta)
            if isinstance(left, numbers) and isinstance(right, numbers):
                try:
                    return _ARITHMETIC[type(node.op)](left, right)
                except (ArithmeticError, TypeError) as exc:
                    raise Unknown("arithmetic") from exc
            if isinstance(node.op, ast.Add) and type(left) is type(right) and isinstance(left, str):
                return left + right
            raise Unknown("binop")
        if isinstance(node, ast.Call) and is_duration_call(node):
            return self.duration(node, depth)
        raise Unknown(type(node).__name__)

    def duration(self, call: ast.Call, depth: int) -> timedelta:
        """``timedelta(...)`` or ``pendulum.duration(...)`` with known arguments."""
        if len(call.args) > len(_TIMEDELTA_ARGS) or any(kw.arg is None for kw in call.keywords):
            raise Unknown("duration")
        given = dict(zip(_TIMEDELTA_ARGS, call.args, strict=False))
        for kw in call.keywords:
            if kw.arg not in _TIMEDELTA_ARGS:  # years=, months=: not a fixed length
                raise Unknown(f"duration {kw.arg}")
            given[kw.arg] = kw.value
        values = {k: self.literal(v, depth + 1) for k, v in given.items()}
        if not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in values.values()
        ):
            raise Unknown("duration")
        try:
            return timedelta(**values)
        except (OverflowError, ValueError) as exc:
            raise Unknown("duration") from exc

    def entries(self, node: ast.AST | None, depth: int = 0) -> Entries:
        """The keys a dict expression writes: ``{...}``, ``dict(...)`` or a name for one."""
        if node is None or depth > DEPTH:
            raise Unknown("too deep")
        node = self.resolve(node)
        items: dict[Any, ast.expr] = {}
        spread = False
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None:
                    try:
                        inner = self.entries(value, depth + 1)
                    except Unknown:
                        items, spread = {}, True  # only keys written after it are known
                        continue
                    items.update(inner.items)
                    spread = spread or inner.open
                    continue
                items[self.literal(key, depth + 1)] = value
            return Entries(items, spread)
        if (
            isinstance(node, ast.Call)
            and callee(node) == "dict"
            and isinstance(node.func, ast.Name)
        ):
            if node.args:
                raise Unknown("dict(...)")
            for kw in node.keywords:
                if kw.arg is None:
                    raise Unknown("dict(**...)")
                items[kw.arg] = kw.value
            return Entries(items, False)
        raise Unknown(type(node).__name__)
