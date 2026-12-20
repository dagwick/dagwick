from __future__ import annotations

import ast
import functools
import importlib
import importlib.util
import sys

# The tree of a source is shared (``parse`` is cached), so what a file says is worked out
# once per tree and kept with it: a file that defines many DAGs is read once, not once per
# DAG. The caches hold as many trees as ``parse`` does; nothing changes a tree.
PER_FILE = 64


@functools.lru_cache(maxsize=PER_FILE)
def parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None


DAG_MODULES = ("airflow.sdk", "airflow.decorators")


@functools.lru_cache(maxsize=PER_FILE)
def _dag_decorator(tree: ast.Module):
    names: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in DAG_MODULES:
            names.update(a.asname or a.name for a in node.names if a.name == "dag")
        elif isinstance(node, ast.ImportFrom) and node.module == "airflow":
            modules.update(
                a.asname or a.name for a in node.names if f"airflow.{a.name}" in DAG_MODULES
            )
        elif isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name in DAG_MODULES)

    def is_dag(expr: ast.expr) -> bool:
        target = expr.func if isinstance(expr, ast.Call) else expr
        if isinstance(target, ast.Name):
            return target.id in names
        return (
            isinstance(target, ast.Attribute)
            and target.attr == "dag"
            and ast.unparse(target.value) in modules
        )

    return is_dag


class _ParseTimeCalls(ast.NodeVisitor):
    def __init__(self, match, runs_at_parse) -> None:
        self.match = match
        self.runs_at_parse = runs_at_parse
        self.depth = 0
        self.lines: list[int] = []

    def _deferred(self, body) -> None:
        self.depth += 1
        for stmt in body if isinstance(body, list) else [body]:
            self.visit(stmt)
        self.depth -= 1

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for expr in node.decorator_list:
            self.visit(expr)
        for expr in [*node.args.defaults, *node.args.kw_defaults]:
            if expr is not None:
                self.visit(expr)
        if any(self.runs_at_parse(expr) for expr in node.decorator_list):
            for stmt in node.body:
                self.visit(stmt)
        else:
            self._deferred(node.body)

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expr in [*node.args.defaults, *node.args.kw_defaults]:
            if expr is not None:
                self.visit(expr)
        self._deferred(node.body)

    def visit_Call(self, node: ast.Call) -> None:
        if self.depth == 0 and self.match(node.func):
            self.lines.append(node.lineno)
        self.generic_visit(node)


def _variable_names(tree: ast.Module) -> set[str]:
    names = {"Variable"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("airflow"):
            names.update(a.asname for a in node.names if a.name == "Variable" and a.asname)
    return names


def variable_get_lines(tree: ast.Module) -> list[int]:
    return list(_variable_get_lines(tree))


@functools.lru_cache(maxsize=PER_FILE)
def _variable_get_lines(tree: ast.Module) -> tuple[int, ...]:
    names = _variable_names(tree)

    def is_variable_get(func: ast.expr) -> bool:
        if not (isinstance(func, ast.Attribute) and func.attr == "get"):
            return False
        owner = func.value
        return (isinstance(owner, ast.Name) and owner.id in names) or (
            isinstance(owner, ast.Attribute) and owner.attr == "Variable"
        )

    visitor = _ParseTimeCalls(is_variable_get, _dag_decorator(tree))
    visitor.visit(tree)
    return tuple(sorted(set(visitor.lines)))


def lines_set_true(tree: ast.Module, names: frozenset[str]) -> list[tuple[int, str]]:
    """Where an argument or dict key in ``names`` is set to True: ``(line, name)``.

    Finds ``depends_on_past=True`` on a call and ``"depends_on_past": True`` in a dict,
    such as default_args.
    """
    return list(_lines_set_true(tree, names))


@functools.lru_cache(maxsize=PER_FILE)
def _lines_set_true(tree: ast.Module, names: frozenset[str]) -> tuple[tuple[int, str], ...]:
    found: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword):
            pairs = [(node.arg, node.value)]
        elif isinstance(node, ast.Dict):
            pairs = [
                (key.value, value)
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant)
            ]
        else:
            continue
        for name, value in pairs:
            if name in names and isinstance(value, ast.Constant) and value.value is True:
                found.add((value.lineno, name))
    return tuple(sorted(found))


NEVER_IMPORT = ("airflow.providers.", "airflow.example_dags")


def _import_package(name: str) -> bool:
    parts = name.split(".")
    for i in range(1, len(parts) + 1):
        try:
            spec = importlib.util.find_spec(".".join(parts[:i]))
        except (ImportError, ValueError):
            return False
        if spec is None or spec.submodule_search_locations is None:
            return False
    importlib.import_module(name)
    return True


@functools.lru_cache(maxsize=256)
def airflow_redirects(module: str) -> dict[str, str]:
    if not module.startswith("airflow.") or module.startswith(NEVER_IMPORT):
        return {}
    mod = sys.modules.get(module)
    if mod is None:
        for candidate in (module, module.rpartition(".")[0]):
            try:
                if _import_package(candidate):
                    break
            except Exception:
                return {}
        mod = sys.modules.get(module)
    if mod is None:
        return {}
    hook = vars(mod).get("__getattr__")
    if not (
        isinstance(hook, functools.partial)
        and getattr(hook.func, "__name__", "") == "getattr_with_deprecation"
        and hook.args
        and isinstance(hook.args[0], dict)
    ):
        return {}
    real = vars(mod)
    return {name: target for name, target in hook.args[0].items() if name not in real}


def deprecated_imports(tree: ast.Module) -> list[tuple[int, str, str]]:
    return list(_deprecated_imports(tree))


@functools.lru_cache(maxsize=PER_FILE)
def _deprecated_imports(tree: ast.Module) -> tuple[tuple[int, str, str], ...]:
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
            continue
        redirects = airflow_redirects(node.module)
        for alias in node.names:
            target = redirects.get(alias.name)
            if target:
                found.append((node.lineno, f"{node.module}.{alias.name}", target))
    return tuple(sorted(found))


# --- start_date that changes on every parse -------------------------------------

# Functions that read the clock, by the last part of their name (datetime.now,
# pendulum.today, timezone.utcnow, a days_ago helper), and two that need their module.
CLOCK_CALLS = frozenset({"now", "utcnow", "today", "yesterday", "tomorrow", "days_ago"})
CLOCK_FUNCTIONS = frozenset({"time.time", "time.localtime"})


def _dotted(func: ast.expr) -> str:
    """``datetime.now`` for a call to ``datetime.now``: at most the last three parts."""
    parts: list[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts[:3]))


def _reads_clock(node: ast.AST) -> str | None:
    """The function, like ``datetime.now``, when ``node`` calls one that reads the clock."""
    if not isinstance(node, ast.Call):
        return None
    name = _dotted(node.func)
    if name.rpartition(".")[2] in CLOCK_CALLS or name in CLOCK_FUNCTIONS:
        return name
    return None


def _assign_targets(node: ast.AST) -> list[ast.expr]:
    if isinstance(node, ast.Assign):
        return node.targets
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return [node.target]
    return []


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _outer_parts(node: ast.AST) -> list[ast.AST]:
    """The parts of a function, lambda or class that run in the enclosing scope."""
    if isinstance(node, ast.Lambda):
        return [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
    if isinstance(node, ast.ClassDef):
        return [*node.decorator_list, *node.bases, *node.keywords]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = node.args
        return [
            *node.decorator_list,
            *args.defaults,
            *(d for d in args.kw_defaults if d is not None),
            *([node.returns] if node.returns else []),
        ]
    return []


class _Assignments:
    """The values assigned to plain names, per scope.

    A name resolves in the scope it is used in, then in the enclosing ones, so a local
    ``start = datetime.now()`` inside a task function doesn't stand in for the
    module-level ``start`` a DAG uses.
    """

    def __init__(self, tree: ast.Module) -> None:
        self._scope_of: dict[int, ast.AST] = {}  # id(node) -> the scope it runs in
        self._parent: dict[int, ast.AST] = {}  # id(scope) -> the enclosing scope
        self._values: dict[tuple[int, str], list[tuple[int, ast.expr]]] = {}
        stack: list[tuple[ast.AST, ast.AST]] = [(tree, tree)]
        while stack:
            node, scope = stack.pop()
            self._scope_of[id(node)] = scope
            for target in _assign_targets(node):
                if isinstance(target, ast.Name):
                    key = (id(scope), target.id)
                    self._values.setdefault(key, []).append((node.lineno, node.value))
            if isinstance(node, _SCOPES):
                self._parent[id(node)] = scope
                outer = {id(part) for part in _outer_parts(node)}
                stack.extend(
                    (child, scope if id(child) in outer else node)
                    for child in ast.iter_child_nodes(node)
                )
            else:
                stack.extend((child, scope) for child in ast.iter_child_nodes(node))
        for values in self._values.values():
            values.sort(key=lambda item: item[0])

    def value_of(self, name: ast.Name) -> ast.expr | None:
        """What ``name`` was last set to before it is used, or its first value if set later."""
        scope = self._scope_of.get(id(name))
        while scope is not None:
            values = self._values.get((id(scope), name.id))
            if values:
                before = [value for line, value in values if line < name.lineno]
                return before[-1] if before else values[0][1]
            scope = self._parent.get(id(scope))
        return None


@functools.lru_cache(maxsize=PER_FILE)
def _assignments(tree: ast.Module) -> _Assignments:
    return _Assignments(tree)


def _value_of(assigned: _Assignments, name: ast.Name) -> ast.expr | None:
    return assigned.value_of(name)


def _clock_read(expr: ast.expr, assigned: _Assignments) -> tuple[ast.expr, ast.Call] | None:
    """Where ``expr`` reads the clock, directly or through variables.

    Returns the node in ``expr`` (the call itself, or the variable it goes through) and
    the clock call. Iterative, and each assigned value is followed once.
    """
    followed: set[int] = set()
    stack: list[tuple[ast.expr, ast.Name | None]] = [(expr, None)]
    while stack:
        current, via = stack.pop()
        for node in ast.walk(current):
            if _reads_clock(node):
                return (via or node), node
            if isinstance(node, ast.Name):
                value = _value_of(assigned, node)
                if value is not None and id(value) not in followed:
                    followed.add(id(value))
                    stack.append((value, via or node))
    return None


def _default_args_start_dates(
    expr: ast.expr, assigned: _Assignments, followed: set[int]
) -> list[ast.expr]:
    """The start_date values a default_args expression sets.

    Follows dict literals, ``{**base}``, ``base | {...}``, ``dict(...)`` and variables.
    """
    found: list[ast.expr] = []
    stack = [expr]
    while stack:
        node = stack.pop()
        if id(node) in followed:
            continue
        followed.add(id(node))
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None:
                    stack.append(value)
                elif isinstance(key, ast.Constant) and key.value == "start_date":
                    found.append(value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            stack += [node.left, node.right]
        elif isinstance(node, ast.Call) and _dotted(node.func) == "dict":
            found += [k.value for k in node.keywords if k.arg == "start_date"]
            stack += [*node.args, *(k.value for k in node.keywords if k.arg is None)]
        elif isinstance(node, ast.Name) and (value := _value_of(assigned, node)) is not None:
            stack.append(value)
    return found


class _StartDateCalls(_ParseTimeCalls):
    """Calls that pass start_date=, and whether each one runs when the file is parsed."""

    def __init__(self, runs_at_parse) -> None:
        super().__init__(lambda func: False, runs_at_parse)
        self.found: list[tuple[ast.Call, bool]] = []

    def visit_Call(self, node: ast.Call) -> None:
        if any(keyword.arg == "start_date" for keyword in node.keywords):
            self.found.append((node, self.depth == 0))
        self.generic_visit(node)


def _builds_dag_or_task(call: ast.Call, is_dag) -> bool:
    """DAG(...), a DAG subclass, @dag(...), or a task (it has a task_id=)."""
    if is_dag(call) or any(keyword.arg == "task_id" for keyword in call.keywords):
        return True
    func = call.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    return name.endswith(("DAG", "Dag"))


Span = tuple[int, int]  # first and last line, inclusive


def _inside(node: ast.AST, span: Span | None) -> bool:
    return span is None or (span[0] <= node.lineno and node.end_lineno <= span[1])


def _start_date_values(
    tree: ast.Module, assigned: _Assignments, span: Span | None = None
) -> list[ast.expr]:
    """Every value given to a DAG's or task's start_date, directly or in default_args.

    Calls that build a DAG or a task count wherever they are (DAG factories build them
    inside functions); other calls only when they run at parse time, so a start_date=
    passed to an API inside a task's code is left alone.

    With ``span`` (one DAG's lines, see :func:`dag_span`), only start_date= and
    default_args= written inside it count; the variables they use are still followed
    wherever they are set.
    """
    calls, nodes = _start_date_sites(tree)
    values = [
        keyword.value
        for call in calls
        if _inside(call, span)
        for keyword in call.keywords
        if keyword.arg == "start_date"
    ]
    passed = {
        node.value.id
        for node in nodes
        if isinstance(node, ast.keyword)
        and node.arg == "default_args"
        and isinstance(node.value, ast.Name)
        and _inside(node.value, span)
    }
    followed: set[int] = set()
    for node in nodes:
        if (
            isinstance(node, ast.keyword)
            and node.arg == "default_args"
            and _inside(node.value, span)
        ):
            values += _default_args_start_dates(node.value, assigned, followed)
        for target in _assign_targets(node):
            if isinstance(target, ast.Name) and "default_args" in target.id.lower():
                if span is None or target.id in passed:
                    values += _default_args_start_dates(node.value, assigned, followed)
            elif (  # default_args["start_date"] = ...
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and (
                    target.value.id in passed
                    or (span is None and "default_args" in target.value.id.lower())
                )
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "start_date"
            ):
                values.append(node.value)
    return values


@functools.lru_cache(maxsize=PER_FILE)
def _start_date_sites(tree: ast.Module) -> tuple[tuple[ast.Call, ...], tuple[ast.AST, ...]]:
    """What :func:`_start_date_values` reads, whichever DAG asks: the calls whose
    start_date= counts, and, in walk order, the ``default_args=`` keywords and the
    assignments."""
    is_dag = _dag_decorator(tree)
    calls = _StartDateCalls(is_dag)
    calls.visit(tree)
    counted = tuple(
        call
        for call, at_parse_time in calls.found
        if at_parse_time or _builds_dag_or_task(call, is_dag)
    )
    nodes = tuple(
        node
        for node in ast.walk(tree)
        if (isinstance(node, ast.keyword) and node.arg == "default_args") or _assign_targets(node)
    )
    return counted, nodes


def _str_arg(call: ast.Call, name: str, position: int) -> str | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            value = keyword.value
            return value.value if isinstance(value, ast.Constant) else None
    if len(call.args) > position and isinstance(call.args[position], ast.Constant):
        return call.args[position].value
    return None


def dag_span(tree: ast.Module, dag_id: str) -> Span | None:
    """The lines that define ``dag_id``, when the file defines more than one DAG.

    That is the ``with DAG(...):`` block, the ``DAG(...)`` call, or the ``@dag``
    function. None when the file defines one DAG, or this DAG can't be found by a
    literal dag_id (a DAG factory, for example): then the whole file is about it.
    """
    count, nodes = _dags_defined(tree)
    if count < 2:
        return None
    mine = nodes.get(dag_id, ())
    if len(mine) != 1:
        return None
    node = mine[0]
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", ()))])
    return first, node.end_lineno


@functools.lru_cache(maxsize=PER_FILE)
def _dags_defined(tree: ast.Module) -> tuple[int, dict[str | None, tuple[ast.AST, ...]]]:
    """How many DAG definitions the file has, and the nodes defining each dag_id."""
    is_dag = _dag_decorator(tree)
    with_blocks = {
        id(item.context_expr): node
        for node in ast.walk(tree)
        if isinstance(node, (ast.With, ast.AsyncWith))
        for item in node.items
    }
    defined: list[tuple[str | None, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for deco in node.decorator_list:
                if is_dag(deco):
                    call = deco if isinstance(deco, ast.Call) else None
                    defined.append(((call and _str_arg(call, "dag_id", 0)) or node.name, node))
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name == "DAG":
                defined.append((_str_arg(node, "dag_id", 0), with_blocks.get(id(node), node)))
    by_id: dict[str | None, list[ast.AST]] = {}
    for found, node in defined:
        by_id.setdefault(found, []).append(node)
    return len(defined), {found: tuple(nodes) for found, nodes in by_id.items()}


def moving_start_dates(tree: ast.Module, span: Span | None = None) -> list[tuple[int, str]]:
    """start_date values that read the clock, so they change on every parse.

    Each is ``(line, what)``: ``(12, "datetime.now()")``, or for a variable
    ``(20, "START (datetime.now() on line 5)")``. With ``span``, only those one DAG
    uses (see :func:`dag_span`).
    """
    assigned = _assignments(tree)
    checked: set[int] = set()
    found: set[tuple[int, str]] = set()
    for value in _start_date_values(tree, assigned, span):
        if id(value) in checked:
            continue
        checked.add(id(value))
        read = _clock_read(value, assigned)
        if read is None:
            continue
        site, call = read
        clock = f"{_reads_clock(call)}()"
        if isinstance(site, ast.Name):
            found.add((site.lineno, f"{site.id} ({clock} on line {call.lineno})"))
        else:
            found.add((call.lineno, clock))
    return sorted(found)
