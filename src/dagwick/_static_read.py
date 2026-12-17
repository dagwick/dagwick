"""Static mode: the tasks, arguments and dependencies a DAG file shows.

Reads one parsed file (never runs it) and answers, for each DAG that
:func:`dagwick.static.find_dags` found:

- **which tasks it has**, but only when every task is visible: a task made in a loop,
  under a condition, by a helper function, or a call that might make one, makes the
  task list unknown;
- **each task's arguments**: the operator call or ``@task(...)``, then the
  ``default_args`` of its task groups and of the DAG;
- **the dependencies**: ``>>``, ``<<``, ``set_upstream`` / ``set_downstream``,
  ``chain``, ``chain_linear``, ``cross_downstream`` and TaskFlow results passed to a
  task. Anything else that could add an edge makes the dependencies unknown.

Unknown is never guessed: the caller turns it into SKIP.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from dagwick._literal import MISSING, Evaluator, Unknown, callee
from dagwick.lint import _decorator_name

# Calls that chain or wrap a task without making a new one.
TASK_CHAIN = frozenset({"expand", "expand_kwargs", "partial", "override"})
CHAIN_FUNCTIONS = frozenset({"chain", "chain_linear", "cross_downstream"})
SET_RELATIVES = frozenset({"set_upstream", "set_downstream"})
# Lower-case calls that never make a task, so they may appear in a DAG's body.
SAFE_CALLS = frozenset(
    {
        "print",
        "len",
        "range",
        "list",
        "dict",
        "set",
        "tuple",
        "str",
        "int",
        "float",
        "bool",
        "sorted",
        "timedelta",
        "datetime",
        "duration",
        "date",
        "now",
        "today",
        "utcnow",
        "get",
        "getenv",
        "getLogger",
        "debug",
        "info",
        "warning",
        "error",
        "dedent",
        "join",
        "format",
        "chain",
        "chain_linear",
        "cross_downstream",
        "set_upstream",
        "set_downstream",
        "set_dependency",
    }
)
_HIDES = (
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.If,
    ast.IfExp,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.Match,
    ast.ExceptHandler,
    ast.ClassDef,
)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class Group:
    """A task group around a task: its id prefix and its default_args."""

    prefix: str | None  # "" when prefix_group_id=False; None when not a literal
    default_args: ast.expr | None
    key: int = 0  # the group, for dependencies on it: id() of its TaskGroup(...) or call


@dataclass(frozen=True)
class GroupRef:
    """A task group used in a dependency (``start >> my_group``)."""

    key: int


Endpoint = int | GroupRef  # a task (its site index) or a task group


@dataclass
class Site:
    """One task, where the file makes it."""

    task_id: str
    args: ast.Call | None  # the call with the task's own arguments
    node: ast.AST  # the expression that is the task (its value is the task)
    where: ast.AST  # where it is made, for finding its DAG (a task group's call site)
    groups: list[Group] = field(default_factory=list)  # innermost first
    taskflow: bool = False  # a @task function call
    override: bool = False  # .override(...): arguments set at the call


@dataclass
class Read:
    """What one file shows about its tasks."""

    sites: list[Site] = field(default_factory=list)
    hidden: list[ast.AST] = field(default_factory=list)  # places a task may be made unseen
    edges: set[tuple[int, int]] = field(default_factory=set)  # (upstream, downstream) site ids
    edges_known: bool = True


def _callable_name(node: ast.AST) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Name):
        return target.id
    return target.attr if isinstance(target, ast.Attribute) else ""


def _str_kw(call: ast.Call, name: str, ev: Evaluator, position: int | None = None) -> Any:
    """A keyword's literal value (or the positional one); MISSING if not given."""
    for kw in call.keywords:
        if kw.arg == name:
            return ev.literal(kw.value)
    if position is not None and len(call.args) > position:
        return ev.literal(call.args[position])
    return MISSING


class Reader:
    """Reads the tasks and dependencies of one parsed DAG file."""

    def __init__(self, tree: ast.Module, ev: Evaluator) -> None:
        self.tree = tree
        self.ev = ev
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        # Functions defined once in the file, by name, and what they are.
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.kinds: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, _FUNCTIONS) and ev.names.counts[node.name] == 1:
                self.functions[node.name] = node
                kinds = {_decorator_name(d) for d in node.decorator_list}
                kind = next((k for k in ("dag", "task", "task_group") if k in kinds), "")
                self.kinds[node.name] = kind or (
                    "other" if not node.decorator_list else "decorated"
                )
        self.read = Read()
        self.calls: dict[str, list[ast.Call]] = {}  # task / task group function -> its calls
        self._collect()

    # --- tasks -------------------------------------------------------------------

    def _climb(self, node: ast.AST) -> tuple[ast.AST, bool, bool]:
        """From a reference to a function, up through ``.override(...)``, ``.expand(...)``
        and the call: (outermost expression, called, overridden)."""
        cur, called, override = node, False, False
        while True:
            parent = self.parents.get(cur)
            if isinstance(parent, ast.Call) and parent.func is cur:
                cur, called = parent, True
            elif (
                isinstance(parent, ast.Attribute)
                and parent.value is cur
                and parent.attr in TASK_CHAIN
            ):
                override = override or parent.attr == "override"
                cur = parent
            else:
                return cur, called, override

    def _collect(self) -> None:
        operators: list[ast.Call] = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                kind = self.kinds.get(node.id)
                if kind in ("task", "task_group"):
                    top, called, _ = self._climb(node)
                    if called and isinstance(top, ast.Call):
                        self.calls.setdefault(node.id, []).append(top)
                    else:
                        self.read.hidden.append(node)  # passed on: who calls it is unknown
            elif isinstance(node, ast.Call) and callee(node) != "DAG":
                operators.append(node)
        # Task groups must all be known before a task's context is read.
        for call in operators:
            self._operator(call)
        for name, calls in self.calls.items():
            if self.kinds[name] == "task":
                for call in calls:
                    self._taskflow(name, call)

    def _operator(self, call: ast.Call) -> None:
        given = next((kw for kw in call.keywords if kw.arg == "task_id"), None)
        func = call.func
        if isinstance(func, ast.Attribute) and func.attr == "override":
            return  # a @task function's .override(...): read as its call
        parent = self.parents.get(call)
        if isinstance(parent, _FUNCTIONS) and call in parent.decorator_list:
            return  # @task(task_id=...): the task is made where the function is called
        if _decorator_name(call) == "task" and given is not None:
            self.read.hidden.append(call)  # task(task_id=...)(f): made where that is called
            return
        if given is None:
            name = _callable_name(call)
            if name[:1].isupper() and name.endswith(("Operator", "Sensor")):
                self.read.hidden.append(call)  # a task whose task_id isn't a keyword
            return
        try:
            task_id = self.ev.literal(given.value)
        except Unknown:
            task_id = None
        if not isinstance(task_id, str):
            self.read.hidden.append(call)
            return
        top, _called, _ = self._climb(call)  # BashOperator.partial(...).expand(...)
        self._add(Site(task_id, call, top, top))

    def _taskflow(self, name: str, call: ast.Call) -> None:
        function = self.functions[name]
        deco = next(d for d in function.decorator_list if _decorator_name(d) == "task")
        args = deco if isinstance(deco, ast.Call) else None
        task_id: Any = name
        if args is not None:
            try:
                given = _str_kw(args, "task_id", self.ev)
            except Unknown:
                given = None
            task_id = name if given is MISSING else given
        override = self._overridden(call)
        if not isinstance(task_id, str):
            self.read.hidden.append(call)
            return
        if len(self.calls[name]) > 1:
            self.read.hidden.append(call)  # each call is a task: extract, extract__1, ...
        self._add(Site(task_id, args, call, call, taskflow=True, override=override))

    def _overridden(self, call: ast.Call) -> bool:
        """Whether the call goes through ``.override(...)``; one that sets the task_id
        makes a task static mode can't name."""
        overrides = [
            n
            for n in ast.walk(call.func)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "override"
        ]
        if any(kw.arg in ("task_id", None) for o in overrides for kw in o.keywords):
            self.read.hidden.append(call)
        return bool(overrides)

    def _add(self, site: Site) -> None:
        where, groups, hidden = self._context(site.where)
        site.where, site.groups = where, groups
        if hidden or any(g.prefix is None for g in groups):
            self.read.hidden.append(where)
        prefix = ".".join(g.prefix for g in reversed(groups) if g.prefix)
        if prefix:
            site.task_id = f"{prefix}.{site.task_id}"
        self.read.sites.append(site)

    def _context(self, node: ast.AST) -> tuple[ast.AST, list[Group], bool]:
        """Where a task is made, for finding its DAG; the task groups around it; and
        whether it is made in a loop, under a condition or by a function (hidden)."""
        groups: list[Group] = []
        cur = node
        for _ in range(100):  # task groups calling task groups: never loop forever
            parent = self.parents.get(cur)
            if parent is None:
                return node, groups, False
            if isinstance(parent, _HIDES) and not (
                isinstance(parent, ast.If) and cur is parent.test
            ):
                return node, groups, True
            if isinstance(parent, (ast.With, ast.AsyncWith)):
                for item in parent.items:
                    expr = item.context_expr
                    if isinstance(expr, ast.Call) and callee(expr) == "TaskGroup":
                        groups.append(self._group(expr, None, id(expr)))
            if isinstance(parent, _FUNCTIONS):
                kind = self.kinds.get(parent.name)
                if kind == "dag":
                    return node, groups, False
                if kind != "task_group" or len(self.calls.get(parent.name, ())) != 1:
                    return node, groups, True
                deco = next(d for d in parent.decorator_list if _decorator_name(d) == "task_group")
                call = self.calls[parent.name][0]
                deco_call = deco if isinstance(deco, ast.Call) else None
                groups.append(self._group(deco_call, parent, id(call)))
                node = cur = call  # go on from where it is called
                continue
            cur = parent
        return node, groups, True

    def _group(self, call: ast.Call | None, function: ast.AST | None, key: int) -> Group:
        default_args = None
        prefix: str | None = getattr(function, "name", None)
        if call is not None:
            default_args = next((k.value for k in call.keywords if k.arg == "default_args"), None)
            try:
                given = _str_kw(call, "group_id", self.ev, None if function else 0)
                if given is not MISSING:
                    prefix = given if isinstance(given, str) else None
                use_prefix = _str_kw(call, "prefix_group_id", self.ev)
                if use_prefix is not MISSING and not use_prefix:
                    prefix = ""
            except Unknown:
                prefix = None
        return Group(prefix, default_args, key)

    # --- calls in a DAG's body that might make tasks ------------------------------

    def unseen_calls(self, body: list[ast.stmt], strict: bool) -> list[ast.AST]:
        """Calls in these statements that might make a task Dagwick can't see.

        ``strict`` is for a DAG's own body (a ``with DAG`` block, a ``@dag`` function):
        any call that isn't known to leave the tasks alone counts. Outside it, only
        calls of the file's own helper functions and of operators do.
        """
        found: list[ast.AST] = []
        for stmt in body:
            for node in self._statements(stmt):
                value = getattr(node, "value", None)
                if isinstance(node, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return)) and value:
                    found.extend(c for c in self._candidates(value) if self._unseen(c, strict))
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        found.extend(
                            c
                            for c in self._candidates(item.context_expr)
                            if self._unseen(c, strict)
                        )
        return found

    def _statements(self, stmt: ast.stmt) -> list[ast.stmt]:
        """A statement and those nested in it, but not in function or class bodies."""
        out = [stmt]
        if isinstance(stmt, (*_FUNCTIONS, ast.ClassDef)):
            return []
        for name in ("body", "orelse", "finalbody", "handlers", "cases"):
            for child in getattr(stmt, name, ()):
                inner = getattr(child, "body", None) if not isinstance(child, ast.stmt) else None
                for s in inner if inner is not None else [child]:
                    out.extend(self._statements(s))
        return out

    def _candidates(self, expr: ast.AST) -> list[ast.AST]:
        if isinstance(expr, ast.Call):
            found: list[ast.AST] = [expr]
            name = callee(expr)
            if name in CHAIN_FUNCTIONS:
                for arg in expr.args:
                    found.extend(self._candidates(arg))
            elif isinstance(expr.func, ast.Attribute) and (
                name in SET_RELATIVES or name in TASK_CHAIN
            ):
                found.extend(self._candidates(expr.func.value))
                if name in SET_RELATIVES:
                    for arg in expr.args:
                        found.extend(self._candidates(arg))
            elif isinstance(expr.func, ast.Call):  # f.override(...)()
                found.extend(self._candidates(expr.func))
            return found
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.RShift, ast.LShift)):
            return self._candidates(expr.left) + self._candidates(expr.right)
        if isinstance(expr, (ast.List, ast.Tuple)):
            return [c for e in expr.elts for c in self._candidates(e)]
        if isinstance(expr, ast.Starred):
            return [expr]
        return []

    def _unseen(self, node: ast.AST, strict: bool) -> bool:
        if isinstance(node, ast.Starred):
            return strict
        if not isinstance(node, ast.Call):
            return False
        if any(s.args is node or s.node is node for s in self.read.sites):
            return False
        name = callee(node)
        func = node.func
        if name == "DAG" or name in TASK_CHAIN:
            return False
        if isinstance(func, ast.Name) and func.id in self.kinds:
            return self.kinds[func.id] not in ("dag", "task", "task_group")
        if name[:1].isupper():
            return name.endswith(("Operator", "Sensor"))
        return strict and name not in SAFE_CALLS

    # --- dependencies ------------------------------------------------------------

    def edges(self) -> None:
        """Read every dependency in the file; any that can't be read makes them unknown."""
        self._by_node = {id(s.node): i for i, s in enumerate(self.read.sites)}
        self._task_names = {
            target.id
            for node in ast.walk(self.tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name) and self._holds_task(node.value)
        }
        # Task groups a dependency can name: a @task_group call, or ``with TaskGroup() as g``.
        self._group_calls = {
            id(calls[0]): self.functions[name]
            for name, calls in self.calls.items()
            if self.kinds[name] == "task_group" and len(calls) == 1
        }
        self._group_names = {
            item.optional_vars.id: id(item.context_expr)
            for node in ast.walk(self.tree)
            if isinstance(node, (ast.With, ast.AsyncWith))
            for item in node.items
            if isinstance(item.optional_vars, ast.Name)
            and isinstance(item.context_expr, ast.Call)
            and callee(item.context_expr) == "TaskGroup"
            and self.ev.names.counts[item.optional_vars.id] == 1
        }
        self._group_parameters()
        self._pending: list[tuple[list[Endpoint], list[Endpoint]]] = []
        for node in ast.walk(self.tree):
            self._edges_at(node)
        for i, site in enumerate(self.read.sites):
            refs = [r for v in self._arguments(site.node) for r in self._refs(v)]
            if refs and (not site.taskflow or any(isinstance(r, GroupRef) for r in refs)):
                self.read.edges_known = False  # an XComArg in an operator's arguments
            self._pending.append((refs, [i]))
        self._settle()

    def _group_parameters(self) -> None:
        """What a @task_group function's parameters are given at its one call, so a task
        result passed into the group links to the tasks that use it."""
        self._params: dict[str, ast.expr] = {}
        self._group_params: set[str] = set()
        for name, calls in self.calls.items():
            if self.kinds[name] != "task_group":
                continue
            args = self.functions[name].args
            positional = [*args.posonlyargs, *args.args]
            self._group_params.update(a.arg for a in [*positional, *args.kwonlyargs])
            if len(calls) != 1 or any(isinstance(a, ast.Starred) for a in calls[0].args):
                continue
            given = dict(zip((a.arg for a in positional), calls[0].args, strict=False))
            given.update((kw.arg, kw.value) for kw in calls[0].keywords if kw.arg)
            self._params.update(
                (param, value) for param, value in given.items() if self.ev.names.counts[param] == 1
            )

    def _settle(self) -> None:
        """Turn the dependencies read into task edges: a task group stands for its last
        tasks upstream and its first tasks downstream, like in Airflow."""
        tasks_only = {
            (u, d)
            for ups, downs in self._pending
            for u in ups
            for d in downs
            if isinstance(u, int) and isinstance(d, int)
        }
        members: dict[int, set[int]] = {}
        for i, site in enumerate(self.read.sites):
            for group in site.groups:
                members.setdefault(group.key, set()).add(i)

        def ends(point: Endpoint, upstream: bool) -> list[int]:
            if isinstance(point, int):
                return [point]
            inside = members.get(point.key, set())
            if upstream:  # the group's leaves
                return [t for t in inside if not any(u == t and d in inside for u, d in tasks_only)]
            return [t for t in inside if not any(d == t and u in inside for u, d in tasks_only)]

        self.read.edges = {
            (u, d)
            for ups, downs in self._pending
            for a in ups
            for u in ends(a, upstream=True)
            for b in downs
            for d in ends(b, upstream=False)
        }

    def _holds_task(self, expr: ast.AST) -> bool:
        return any(
            id(n) in self._by_node or (isinstance(n, ast.Attribute) and n.attr == "output")
            for n in ast.walk(expr)
        )

    @staticmethod
    def _arguments(node: ast.AST) -> list[ast.expr]:
        """Every argument passed along a task's calls: ``f.partial(a=1).expand(b=x)``."""
        values: list[ast.expr] = []
        while True:
            if isinstance(node, ast.Call):
                values += [*node.args, *(kw.value for kw in node.keywords)]
                node = node.func
            elif isinstance(node, ast.Attribute):
                node = node.value
            else:
                return values

    def _edges_at(self, node: ast.AST) -> None:
        try:
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.RShift, ast.LShift)):
                parent = self.parents.get(node)
                if not (
                    isinstance(parent, ast.BinOp)
                    and isinstance(parent.op, (ast.RShift, ast.LShift))
                ):
                    self._shift(node)
            elif isinstance(node, ast.Call):
                self._call_edges(node)
        except Unknown:
            self.read.edges_known = False

    def tasks_of(self, expr: ast.AST, depth: int = 0) -> list[Endpoint]:
        """The tasks (site indexes) or task groups an expression is, or Unknown."""
        if depth > 20:
            raise Unknown("too deep")
        if id(expr) in self._by_node:
            return [self._by_node[id(expr)]]
        if id(expr) in self._group_calls:
            returned = self._returned(self._group_calls[id(expr)])
            if returned is None:
                return [GroupRef(id(expr))]
            return self.tasks_of(returned, depth + 1)
        if isinstance(expr, ast.Name):
            value = self.ev.names.bound(expr.id)
            if value is not None:
                return self.tasks_of(value, depth + 1)
            if expr.id in self._group_names:
                return [GroupRef(self._group_names[expr.id])]
            raise Unknown(expr.id)
        if isinstance(expr, ast.Attribute) and expr.attr == "output":
            return self.tasks_of(expr.value, depth + 1)
        if isinstance(expr, ast.Subscript):
            return self.tasks_of(expr.value, depth + 1)
        if isinstance(expr, (ast.List, ast.Tuple)):
            return [t for e in expr.elts for t in self.tasks_of(e, depth + 1)]
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.RShift, ast.LShift)):
            return self._shift(expr)
        raise Unknown(type(expr).__name__)

    @staticmethod
    def _returned(function: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.expr | None:
        """What a @task_group function returns (its call is then that), or None."""
        returns: list[ast.Return] = []
        todo: list[ast.AST] = list(function.body)
        while todo:
            node = todo.pop()
            if isinstance(node, ast.Return):
                returns.append(node)
            if not isinstance(node, (*_FUNCTIONS, ast.Lambda, ast.ClassDef)):
                todo.extend(ast.iter_child_nodes(node))
        values = [
            r.value
            for r in returns
            if r.value is not None
            and not (isinstance(r.value, ast.Constant) and r.value.value is None)
        ]
        if not values:
            return None
        if len(values) > 1 or len(returns) > 1:
            raise Unknown("returns")
        return values[0]

    def _link(self, upstream: list[Endpoint], downstream: list[Endpoint]) -> None:
        self._pending.append((upstream, downstream))

    def _shift(self, node: ast.BinOp) -> list[Endpoint]:
        left = self.tasks_of(node.left)
        right = self.tasks_of(node.right)
        if isinstance(node.op, ast.RShift):
            self._link(left, right)
        else:
            self._link(right, left)
        return right

    def _call_edges(self, call: ast.Call) -> None:
        name = callee(call)
        if name in SET_RELATIVES and isinstance(call.func, ast.Attribute):
            if len(call.args) != 1 or call.keywords:
                raise Unknown(name)
            me, them = self.tasks_of(call.func.value), self.tasks_of(call.args[0])
            if name == "set_upstream":
                self._link(them, me)
            else:
                self._link(me, them)
        elif name in CHAIN_FUNCTIONS and isinstance(call.func, (ast.Name, ast.Attribute)):
            if call.keywords or any(isinstance(a, ast.Starred) for a in call.args):
                raise Unknown(name)
            groups = [self.tasks_of(a) for a in call.args]
            if name == "cross_downstream":
                if len(groups) != 2:
                    raise Unknown(name)
                self._link(groups[0], groups[1])
                return
            for before, after in pairwise(groups):
                if name == "chain" and len(before) > 1 and len(after) > 1:
                    if len(before) != len(after):
                        raise Unknown(name)
                    for one, other in zip(before, after, strict=True):
                        self._link([one], [other])
                else:
                    self._link(before, after)
        elif name in ("set_dependency", "add_edge"):
            raise Unknown(name)

    def _refs(self, expr: ast.AST, depth: int = 0) -> list[Endpoint]:
        """The tasks an argument refers to (XComArgs: a task's result or ``.output``)."""
        if depth > 20:
            self.read.edges_known = False
            return []
        if isinstance(expr, ast.Lambda):
            return []
        if (
            id(expr) in self._by_node
            or id(expr) in self._group_calls
            or (isinstance(expr, ast.Attribute) and expr.attr == "output")
        ):
            try:
                return self.tasks_of(expr)
            except Unknown:
                self.read.edges_known = False
                return []
        if isinstance(expr, ast.Name):
            value = self.ev.names.bound(expr.id)
            if value is not None:
                return self._refs(value, depth + 1)
            if expr.id in self._params:  # a task group's parameter: what its call passes
                return self._refs(self._params[expr.id], depth + 1)
            if expr.id in self._task_names or expr.id in self._group_params:
                self.read.edges_known = False  # may be a task, but which one isn't known
            return []
        return [r for child in ast.iter_child_nodes(expr) for r in self._refs(child, depth + 1)]
