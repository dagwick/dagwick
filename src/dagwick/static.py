"""Static mode: find and score DAGs from their source, without Airflow.

``dagwick check --static`` reads each DAG file with ``ast``. It never imports or
runs it, and never imports Airflow, so it works on Airflow 2 and where Airflow isn't
installed at all. Each DAG it finds becomes a :class:`StaticDag`, a stand-in that
knows only what the file shows: its dag_id, its file, the tasks with a literal
task_id, and whether it sets a ``start_date``. Asking it for anything else raises
:class:`~dagwick.core.NotVisible`, which the engine turns into SKIP ("Not visible in
the source"): static mode never fails a check on something it can't see.
"""

from __future__ import annotations

import ast
import os
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dagwick.core import Context, NotVisible, score_dag
from dagwick.lint import Locator, _decorator_name, _str_arg
from dagwick.settings import Scoring


class _Unknown:
    """Raises NotVisible for any attribute it wasn't given."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)  # copy, pickle and friends probe dunders
        raise NotVisible(name)


class InSource(_Unknown):
    """A value the file sets, but that static mode doesn't evaluate."""

    def __init__(self, what: str) -> None:
        self.what = what

    def __repr__(self) -> str:
        return f"<{self.what} set in the source>"


class StaticTask(_Unknown):
    """A task with a literal task_id; nothing else about it is known."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id

    def __repr__(self) -> str:
        return f"<StaticTask {self.task_id}>"


_MISSING: Any = object()


class StaticDag(_Unknown):
    """What the source shows of one DAG, passed to ``score_dag`` like a loaded DAG."""

    def __init__(
        self,
        dag_id: str,
        fileloc: str,
        tasks: Sequence[StaticTask] = (),
        start_date: Any = _MISSING,
    ) -> None:
        self.dag_id = dag_id
        self.fileloc = fileloc
        self.tasks = list(tasks)
        self.task_ids = [t.task_id for t in self.tasks]
        self._start_date = start_date

    @property
    def start_date(self) -> Any:
        if self._start_date is _MISSING:
            raise NotVisible("start_date")
        return self._start_date

    def __repr__(self) -> str:
        return f"<StaticDag {self.dag_id}>"


# --- finding DAGs in the source -------------------------------------------------


@dataclass
class Definition:
    """One DAG definition in a file."""

    dag_id: str
    node: ast.AST  # the DAG(...) call or the @dag function
    call: ast.Call | None  # the call that holds the DAG's arguments
    span: tuple[int, int] | None = None  # lines whose tasks belong to it
    var: str | None = None  # the variable it is assigned to (``dag = DAG(...)``)


@dataclass
class Found:
    """The DAGs one file defines, as far as the source shows."""

    dags: list[Definition] = field(default_factory=list)
    unresolved: int = 0  # DAG definitions whose dag_id isn't a literal (factories)


def _callee(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _module_strings(tree: ast.Module) -> dict[str, str]:
    """Module-level names assigned exactly once, to a string literal (``DAG_ID = "x"``)."""
    counts: Counter[str] = Counter()
    values: dict[str, str] = {}
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For, ast.AsyncFor, ast.NamedExpr)):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [i.optional_vars for i in node.items if i.optional_vars is not None]
        for target in targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name):
                    counts[name.id] += 1
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            values[target.id] = value.value
    return {name: value for name, value in values.items() if counts[name] == 1}


def _string(node: ast.AST | None, strings: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return strings.get(node.id)
    return None


def _dag_id_arg(call: ast.Call, strings: dict[str, str]) -> tuple[bool, str | None]:
    """(given, dag_id): whether the call passes a dag_id, and its value when literal."""
    for kw in call.keywords:
        if kw.arg == "dag_id":
            return True, _string(kw.value, strings)
    if call.args:
        return True, _string(call.args[0], strings)
    return False, None


def _called_names(tree: ast.Module) -> set[str]:
    return {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def _span(node: ast.AST) -> tuple[int, int]:
    first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", ()))])
    return first, node.end_lineno or node.lineno


def find_dags(tree: ast.Module) -> Found:
    """Every DAG definition: ``DAG(...)``, ``with DAG(...)`` and called ``@dag`` functions.

    The dag_id must be a literal, or a module-level name assigned a literal once.
    Other definitions (a DAG factory building ids in a loop, an ``@asset`` function)
    are only counted, so a check like ``file_name`` knows the file defines more DAGs.
    """
    strings = _module_strings(tree)
    called = _called_names(tree)
    with_blocks: dict[int, tuple[ast.AST, str | None]] = {}
    assigned_to: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                var = item.optional_vars
                name = var.id if isinstance(var, ast.Name) else None
                with_blocks[id(item.context_expr)] = (node, name)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            assigned_to[id(node.value)] = node.targets[0].id
    found = Found()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for deco in node.decorator_list:
                kind = _decorator_name(deco)
                if kind == "asset":  # @asset builds a DAG of its own; not scored here
                    found.unresolved += 1
                    continue
                if kind != "dag":
                    continue
                if node.name not in called:
                    continue  # never called, so it never builds a DAG
                call = deco if isinstance(deco, ast.Call) else None
                given, dag_id = _dag_id_arg(call, strings) if call else (False, None)
                if given and dag_id is None:
                    found.unresolved += 1
                    continue
                found.dags.append(Definition(dag_id or node.name, node, call, _span(node)))
        elif isinstance(node, ast.Call) and _callee(node) == "DAG":
            _given, dag_id = _dag_id_arg(node, strings)
            if dag_id is None:
                found.unresolved += 1
                continue
            block, var = with_blocks.get(id(node), (None, None))
            span = _span(block) if block is not None else None
            var = var or assigned_to.get(id(node))
            found.dags.append(Definition(dag_id, node, node, span, var))
    found.dags.sort(key=lambda d: (d.node.lineno, d.node.col_offset))
    return found


def _task_dag(node: ast.AST) -> str | None:
    """The variable a task names with ``dag=``, if any."""
    if isinstance(node, ast.Call):
        for kw in node.keywords:
            if kw.arg == "dag" and isinstance(kw.value, ast.Name):
                return kw.value.id
    return None


def _owner(node: ast.AST, dags: list[Definition]) -> Definition | None:
    """The DAG a task belongs to: the one it names with ``dag=``, else the innermost
    ``with DAG`` block or ``@dag`` function around it."""
    var = _task_dag(node)
    if var is not None:
        named = [d for d in dags if d.var == var]
        return named[0] if len(named) == 1 else None
    around = [
        (d.span[0], i, d)
        for i, d in enumerate(dags)
        if d.span is not None and d.span[0] <= node.lineno <= d.span[1]
    ]
    return max(around)[2] if around else None


def task_nodes(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """Every task with a literal task_id, as :class:`~dagwick.lint.Locator` finds them
    (``task_id="..."`` in a call, or a ``@task`` function), each place it appears."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for deco in node.decorator_list:
                if _decorator_name(deco) == "task":
                    call = deco if isinstance(deco, ast.Call) else None
                    yield (call and _str_arg(call, "task_id")) or node.name, node
        elif isinstance(node, ast.Call) and _callee(node) != "DAG":
            task_id = _str_arg(node, "task_id")
            if task_id:
                yield task_id, node


def tasks_by_dag(tree: ast.Module, found: Found) -> dict[str, list[StaticTask]]:
    """The tasks with a literal task_id, per dag_id.

    In a file with one DAG, every task is its. With several, a task belongs to the
    DAG it names with ``dag=`` or is defined inside; any other task is left out.
    """
    ids: dict[str, dict[str, None]] = {d.dag_id: {} for d in found.dags}  # ordered sets
    single = len(found.dags) == 1 and not found.unresolved
    for task_id, node in sorted(task_nodes(tree), key=lambda t: (t[1].lineno, t[1].col_offset)):
        owner = found.dags[0] if single else _owner(node, found.dags)
        if owner is not None:
            ids[owner.dag_id][task_id] = None
    return {dag_id: [StaticTask(t) for t in tasks] for dag_id, tasks in ids.items()}


def _dict_start_date(value: ast.AST | None, loc: Locator) -> Any:
    """``start_date`` in a ``default_args`` dict literal: None, InSource or _MISSING."""
    if isinstance(value, ast.Name):
        value = loc.assigned.get(value.id)
    if not isinstance(value, ast.Dict):
        return _MISSING
    for key, item in zip(value.keys, value.values, strict=True):
        if isinstance(key, ast.Constant) and key.value == "start_date":
            if isinstance(item, ast.Constant) and item.value is None:
                return None
            return InSource("start_date")
    return _MISSING


def start_date(definition: Definition, loc: Locator) -> Any:
    """A DAG's start_date as far as the file shows: InSource, None, or _MISSING."""
    call = definition.call
    if call is None:
        return _MISSING
    for kw in call.keywords:
        if kw.arg == "start_date":
            if isinstance(kw.value, ast.Constant) and kw.value.value is None:
                return None
            return InSource("start_date")
    for kw in call.keywords:
        if kw.arg == "default_args":
            return _dict_start_date(kw.value, loc)
    return _MISSING


# --- loading files ----------------------------------------------------------------


def might_contain_dag(source: str) -> bool:
    """Airflow's own heuristic: a DAG file mentions both "airflow" and "dag"."""
    lowered = source.lower()
    return "airflow" in lowered and "dag" in lowered


@dataclass
class Loaded:
    """What static mode found in the files it was given."""

    dags: list[tuple[StaticDag, Context]] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)  # file -> why it can't be read
    no_dags: list[str] = field(default_factory=list)  # DAG files with no DAG found


def _files(paths: Sequence[Path]) -> Iterator[tuple[Path, str]]:
    from dagwick.cli import python_files

    for path in paths:
        shown = os.path.relpath if not path.is_absolute() else os.path.abspath
        for file in python_files([path]):
            yield file, shown(os.path.abspath(file))


def load(paths: Sequence[Path]) -> Loaded:
    """Find the DAGs in ``paths`` from their source; never imports a file."""
    loaded = Loaded()
    for file, shown in _files(paths):
        try:
            source = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            loaded.errors[shown] = f"{type(exc).__name__}: {exc}"
            continue
        if not might_contain_dag(source):
            continue
        try:
            tree = ast.parse(source, filename=shown)
        except (SyntaxError, ValueError) as exc:
            loaded.errors[shown] = f"{type(exc).__name__}: {exc}"
            continue
        found = find_dags(tree)
        if not found.dags:
            loaded.no_dags.append(shown)
            continue
        loc = Locator(source)
        tasks = tasks_by_dag(tree, found)
        in_file = len({d.dag_id for d in found.dags}) + found.unresolved
        seen: set[str] = set()
        for definition in found.dags:
            if definition.dag_id in seen:
                continue  # the same dag_id twice: Airflow keeps one
            seen.add(definition.dag_id)
            dag = StaticDag(
                definition.dag_id,
                shown,
                tasks[definition.dag_id],
                start_date(definition, loc),
            )
            context = Context(dags_in_file=in_file, source=source, static=True)
            loaded.dags.append((dag, context))
    return loaded


def score(paths: Sequence[Path], scoring: Scoring) -> tuple[list[dict[str, Any]], Loaded]:
    """Score every DAG static mode finds in ``paths`` with ``scoring``."""
    loaded = load(paths)
    reports = [
        {**score_dag(dag, context, scoring), "file": dag.fileloc} for dag, context in loaded.dags
    ]
    return reports, loaded
