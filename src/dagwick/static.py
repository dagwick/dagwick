"""Static mode: find and score DAGs from their source, without Airflow.

``dagwick check --static`` reads each DAG file with ``ast``. It never imports or
runs it, and never imports Airflow, so it works on Airflow 2 and where Airflow isn't
installed at all. Each DAG it finds becomes a :class:`StaticDag`, a stand-in that
knows only what the file shows: its dag_id, its file, whether it sets a
``start_date``, the DAG arguments written as literals, and, when every task is
visible, its tasks with their arguments and dependencies (read by
:mod:`dagwick._static_read`, values by :mod:`dagwick._literal`). Asking it for
anything else raises :class:`~dagwick.core.NotVisible`, which the engine turns into
SKIP ("Not visible in the source", or why the value isn't known): static mode never
fails a check on something it can't see.
"""

from __future__ import annotations

import ast
import os
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from dagwick._literal import MISSING, Entries, Evaluator, Unknown, callee
from dagwick._static_read import Reader, Site
from dagwick.core import Context, NotVisible, score_dag
from dagwick.lint import Locator, _decorator_name
from dagwick.settings import Scoring


class _Unknown:
    """Raises NotVisible for any attribute it wasn't given."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)  # copy, pickle and friends probe dunders
        # ``_why``: why an attribute isn't known, when there is more to say.
        raise NotVisible(name, self.__dict__.get("_why", {}).get(name))


class InSource(_Unknown):
    """A value the file sets, but that static mode doesn't evaluate."""

    def __init__(self, what: str) -> None:
        self.what = what

    def __repr__(self) -> str:
        return f"<{self.what} set in the source>"


class StaticTask(_Unknown):
    """A task with a literal task_id, and the arguments the file shows for it.

    ``values`` are the known arguments; ``why`` says why others aren't known. The
    dependencies (``upstream_task_ids``, ``downstream_task_ids``) are only set when
    every dependency in the file could be read.
    """

    def __init__(
        self,
        task_id: str,
        values: dict[str, Any] | None = None,
        why: dict[str, str] | None = None,
    ) -> None:
        self.task_id = task_id
        self._why = dict(why or {})
        for name, value in (values or {}).items():
            setattr(self, name, value)

    def __repr__(self) -> str:
        return f"<StaticTask {self.task_id}>"


class NullTimetable:
    """``schedule=None``: named like Airflow's, which is what the checks look at."""

    summary = "None"


class SourceTimetable:
    """A schedule the file sets; ``summary`` is how it is written."""

    def __init__(self, summary: str) -> None:
        self.summary = summary


_MISSING: Any = MISSING


class StaticArgs(Mapping[str, Any]):
    """A ``default_args`` dict the file writes: its keys are known, and the value of
    each key is known when it is a literal (else reading it raises NotVisible)."""

    def __init__(self, entries: Entries, ev: Evaluator) -> None:
        self._entries = entries
        self._ev = ev

    def __getitem__(self, key: str) -> Any:
        try:
            node = self._entries.get(key)
            if node is MISSING:
                raise KeyError(key)
            return self._ev.literal(node)
        except Unknown as exc:
            raise NotVisible(f"default_args[{key!r}]") from exc

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __iter__(self) -> Iterator[str]:
        if self._entries.open:
            raise NotVisible("default_args")
        return iter(self._entries.items)

    def __len__(self) -> int:
        if self._entries.open:
            raise NotVisible("default_args")
        return len(self._entries.items)


class StaticDag(_Unknown):
    """What the source shows of one DAG, passed to ``score_dag`` like a loaded DAG.

    ``tasks`` raises NotVisible when the file may make tasks it doesn't show (in a
    loop, for example); ``visible_tasks`` are the ones it shows either way.
    """

    def __init__(
        self,
        dag_id: str,
        fileloc: str,
        tasks: Sequence[StaticTask] = (),
        start_date: Any = _MISSING,
        *,
        values: dict[str, Any] | None = None,
        why: dict[str, str] | None = None,
        tasks_why: str | None = None,
    ) -> None:
        self.dag_id = dag_id
        self.fileloc = fileloc
        self.visible_tasks = list(tasks)
        self.task_ids = [t.task_id for t in self.visible_tasks]
        self._start_date = start_date
        self._tasks_why = tasks_why
        self._why = dict(why or {})
        for name, value in (values or {}).items():
            setattr(self, name, value)

    @property
    def tasks(self) -> list[StaticTask]:
        if self._tasks_why:
            raise NotVisible("tasks", self._tasks_why)
        return self.visible_tasks

    @property
    def owner(self) -> str:
        """Like Airflow's: the owners of its tasks, comma-separated."""
        return ", ".join(sorted({t.owner for t in self.tasks if t.owner}))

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


def _task_dag(node: ast.AST | None) -> str | None:
    """The variable a task names with ``dag=``, if any."""
    if isinstance(node, ast.Call):
        for kw in node.keywords:
            if kw.arg == "dag" and isinstance(kw.value, ast.Name):
                return kw.value.id
    return None


def _owner(node: ast.AST, dags: list[Definition], args: ast.AST | None = None) -> Definition | None:
    """The DAG a task belongs to: the one it names with ``dag=``, else the innermost
    ``with DAG`` block or ``@dag`` function around it."""
    var = _task_dag(args if args is not None else node)
    if var is not None:
        named = [d for d in dags if d.var == var]
        return named[0] if len(named) == 1 else None
    line = getattr(node, "lineno", 0)
    around = [
        (d.span[0], i, d)
        for i, d in enumerate(dags)
        if d.span is not None and d.span[0] <= line <= d.span[1]
    ]
    return max(around)[2] if around else None


# --- what the file shows about each DAG ----------------------------------------------

TASKS_WHY = (
    "Not every task is visible in the source: the file makes some in a loop, under a "
    "condition or in a function, so the task list isn't known."
)
EDGES_WHY = "Not every dependency between the tasks is visible in the source."
SCHEDULE_WHY = (
    "No schedule in the file: the default is daily on Airflow 2 and no schedule on "
    "Airflow 3, and static mode doesn't know which Airflow runs the DAG."
)
CATCHUP_WHY = (
    "catchup isn't set in the file: the default, [scheduler] catchup_by_default, is "
    "True on Airflow 2 and False on Airflow 3, and can be changed in airflow.cfg."
)
# Arguments whose default comes from Airflow's config when the file doesn't set them.
CONFIG_DEFAULTS = {
    "owner": "[operators] default_owner",
    "retries": "[core] default_task_retries",
    "execution_timeout": "[core] default_task_execution_timeout",
    "email_on_failure": "[email] default_email_on_failure",
    "email_on_retry": "[email] default_email_on_retry",
    "max_active_runs": "[core] max_active_runs_per_dag",
    "max_consecutive_failed_dag_runs": "[core] max_consecutive_failed_dag_runs_per_dag",
}


def _from_config(name: str) -> str:
    return (
        f"{name} isn't set in the file, so it comes from Airflow's config "
        f"({CONFIG_DEFAULTS[name]}), which static mode doesn't know."
    )


# Task attributes the checks read: (argument, kind, default when the file doesn't set it).
# A default of _MISSING: it comes from Airflow's config (CONFIG_DEFAULTS), so it's unknown.
TASK_ARGUMENTS: dict[str, tuple[str, str, Any]] = {
    "owner": ("owner", "str", _MISSING),
    "retries": ("retries", "retries", _MISSING),
    "execution_timeout": ("execution_timeout", "duration", _MISSING),
    "has_on_failure_callback": ("on_failure_callback", "callback", False),
    "has_on_retry_callback": ("on_retry_callback", "callback", False),
    "email": ("email", "literal", None),
    "email_on_failure": ("email_on_failure", "literal", _MISSING),
    "email_on_retry": ("email_on_retry", "literal", _MISSING),
    "depends_on_past": ("depends_on_past", "literal", False),
    "wait_for_downstream": ("wait_for_downstream", "literal", False),
}


class _FileValues:
    """Evaluates DAG and task arguments in one file."""

    def __init__(self, tree: ast.Module, ev: Evaluator) -> None:
        self.ev = ev
        # Attributes set on a variable after it is made: ``dag.doc_md = __doc__``.
        self.set_later: dict[str, dict[str, list[ast.expr | None]]] = {}
        for node in ast.walk(tree):
            targets: list[ast.AST] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]  # x.attr += ...: not a value we can read
            for target in targets:
                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                    attrs = self.set_later.setdefault(target.value.id, {})
                    attrs.setdefault(target.attr, []).append(
                        value if isinstance(node, ast.Assign) and len(targets) == 1 else None
                    )

    # --- evaluating one argument -----------------------------------------------------

    def value(self, node: ast.expr, kind: str) -> Any:
        if kind == "callback":
            return self.callback(node)
        value = self.ev.literal(node)
        if kind == "retries":
            if isinstance(value, str) and value.strip().isdigit():
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int):
                raise Unknown("retries")
        elif kind == "duration":
            if value is not None and not isinstance(value, timedelta):
                raise Unknown("duration")
        elif kind == "str" and not isinstance(value, str):
            raise Unknown("str")
        elif kind == "int" and (isinstance(value, bool) or not isinstance(value, int)):
            raise Unknown("int")
        return value

    def callback(self, node: ast.expr) -> bool:
        """Whether a callback argument is set: a function, a notifier, or a list of them."""
        try:
            value = self.ev.literal(node)
        except Unknown:
            pass
        else:
            if value is None or value in ([], ()):
                return False
            raise Unknown("callback")
        node = self.ev.resolve(node)
        if isinstance(node, (ast.Lambda, ast.Attribute)):
            return True
        if isinstance(node, (ast.List, ast.Tuple)):
            return bool(node.elts)
        if isinstance(node, ast.Name) and self.ev.names.counts[node.id] > 0:
            return True  # a function defined or imported here
        if isinstance(node, ast.Call):
            name = callee(node)
            if name[:1].isupper() or name == "partial":
                return True  # a notifier, or functools.partial(...)
        raise Unknown("callback")

    def timetable(self, node: ast.expr) -> Any:
        try:
            value = self.ev.literal(node)
        except Unknown:
            value = _MISSING
        if value is None:
            return NullTimetable()
        if isinstance(value, (str, timedelta)):
            return SourceTimetable(str(value))
        if value is not _MISSING:
            raise Unknown("schedule")
        node = self.ev.resolve(node)
        if isinstance(node, ast.Call):
            name = callee(node)
            if name == "NullTimetable":
                return NullTimetable()
            if name[:1].isupper() or name == "relativedelta":
                return SourceTimetable(name)  # a timetable, an asset, a delta
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            return SourceTimetable("assets")
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitOr, ast.BitAnd)):
            return SourceTimetable("assets")
        raise Unknown("schedule")

    # --- DAG arguments -----------------------------------------------------------------

    def dag_argument(self, definition: Definition, name: str) -> ast.expr:
        """The DAG argument the file sets, last one wins; MISSING if it doesn't."""
        later = self.set_later.get(definition.var or "", {}).get(name)
        if later:
            if len(later) > 1 or later[0] is None:
                raise Unknown(name)
            return later[0]
        call = definition.call
        if call is None:
            return _MISSING
        for kw in call.keywords:
            if kw.arg == name:
                return kw.value
        if len(call.args) > 1 or any(kw.arg is None for kw in call.keywords):
            raise Unknown(name)  # positional arguments or **kwargs may set it
        return _MISSING

    def dag_values(self, definition: Definition) -> tuple[dict[str, Any], dict[str, str]]:
        values: dict[str, Any] = {}
        why: dict[str, str] = {}

        def read(attr: str, argument: str, kind: str, default: Any, reason: str = "") -> None:
            try:
                node = self.dag_argument(definition, argument)
                if node is _MISSING:
                    if default is _MISSING:
                        why[attr] = reason
                        return
                    values[attr] = default
                else:
                    values[attr] = self.value(node, kind)
            except Unknown:
                pass

        read("dagrun_timeout", "dagrun_timeout", "duration", None)
        read("catchup", "catchup", "literal", _MISSING, CATCHUP_WHY)
        read("max_active_runs", "max_active_runs", "int", _MISSING, _from_config("max_active_runs"))
        read(
            "max_consecutive_failed_dag_runs",
            "max_consecutive_failed_dag_runs",
            "int",
            _MISSING,
            _from_config("max_consecutive_failed_dag_runs"),
        )
        read("has_on_failure_callback", "on_failure_callback", "callback", False)
        read("description", "description", "literal", None)
        self._tags(definition, values)
        self._doc_md(definition, values)
        self._schedule(definition, values, why)
        try:
            node = self.dag_argument(definition, "default_args")
            entries = Entries({}, False) if node is _MISSING else self.ev.entries(node)
            values["default_args"] = StaticArgs(entries, self.ev)
        except Unknown:
            pass
        return values, why

    def _tags(self, definition: Definition, values: dict[str, Any]) -> None:
        try:
            node = self.dag_argument(definition, "tags")
            tags = [] if node is _MISSING else self.ev.literal(node)
        except Unknown:
            return
        if tags is None:
            tags = []
        if isinstance(tags, (list, tuple, set)) and all(isinstance(t, str) for t in tags):
            values["tags"] = sorted(set(tags))

    def _doc_md(self, definition: Definition, values: dict[str, Any]) -> None:
        try:
            node = self.dag_argument(definition, "doc_md")
            doc = None if node is _MISSING else self.ev.literal(node)
        except Unknown:
            return
        if doc is not None and not isinstance(doc, str):
            return
        if not doc and isinstance(definition.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(definition.node, clean=False)  # @dag uses the docstring
        values["doc_md"] = doc

    def _schedule(
        self, definition: Definition, values: dict[str, Any], why: dict[str, str]
    ) -> None:
        try:
            for name in ("schedule", "schedule_interval", "timetable"):  # Airflow 2 names too
                node = self.dag_argument(definition, name)
                if node is not _MISSING:
                    values["timetable"] = self.timetable(node)
                    return
        except Unknown:
            return
        why["timetable"] = why["schedule"] = SCHEDULE_WHY

    # --- task arguments ----------------------------------------------------------------

    def task_argument(self, site: Site, name: str, dag_args: Any) -> ast.expr:
        """A task's argument: its own, else its task groups' and DAG's default_args."""
        args = site.args
        if args is not None:
            for kw in args.keywords:
                if kw.arg == name:
                    return kw.value
            if any(kw.arg is None for kw in args.keywords):
                raise Unknown(name)
        if site.override:
            raise Unknown(name)
        layers: list[Any] = []
        if args is not None:
            layers += [kw.value for kw in args.keywords if kw.arg == "default_args"]
        layers += [g.default_args for g in site.groups if g.default_args is not None]
        layers.append(dag_args)
        for layer in layers:
            if layer is _MISSING:
                continue
            node = self.ev.entries(layer).get(name)
            if node is not _MISSING:
                return node
        return _MISSING

    def _task_value(self, site: Site, attr: str, dag_args: Any) -> tuple[Any, str | None]:
        """(value, why): the value, or _MISSING and why it isn't known (None: no reason)."""
        argument, kind, default = TASK_ARGUMENTS[attr]
        try:
            node = self.task_argument(site, argument, dag_args)
            if node is not _MISSING:
                return self.value(node, kind), None
        except Unknown:
            return _MISSING, None
        if default is _MISSING:
            return _MISSING, _from_config(argument)
        return default, None

    def task(self, site: Site, dag_args: Any) -> StaticTask:
        values: dict[str, Any] = {}
        why: dict[str, str] = {}
        for attr in TASK_ARGUMENTS:
            value, reason = self._task_value(site, attr, dag_args)
            if value is not _MISSING:
                values[attr] = value
            elif reason:
                why[attr] = reason
        return StaticTask(site.task_id, values, why)


def _with_body(definition: Definition, reader: Reader) -> list[ast.stmt]:
    """The statements of a DAG's own body: its ``with DAG`` block or ``@dag`` function."""
    node = definition.node
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.body
    item = reader.parents.get(node)
    block = reader.parents.get(item) if isinstance(item, ast.withitem) else None
    return block.body if isinstance(block, (ast.With, ast.AsyncWith)) else []


def read_dags(tree: ast.Module, found: Found) -> dict[str, tuple[list[StaticTask], dict[str, Any]]]:
    """Each DAG's tasks, and what else the file shows of it (keyword arguments for
    :class:`StaticDag`), by dag_id."""
    ev = Evaluator(tree)
    reader = Reader(tree, ev)
    reader.edges()
    read = reader.read
    dags = found.dags
    single = len(dags) == 1 and not found.unresolved
    hidden: set[str] = set()

    def hide(node: ast.AST) -> None:
        owner = dags[0] if single else _owner(node, dags)
        hidden.update([owner.dag_id] if owner else (d.dag_id for d in dags))

    owners: list[Definition | None] = []
    for site in read.sites:
        owner = dags[0] if single else _owner(site.where, dags, site.args)
        owners.append(owner)
        if owner is None:
            hidden.update(d.dag_id for d in dags)  # a task whose DAG isn't known
    for node in read.hidden:
        hide(node)
    for node in reader.unseen_calls(tree.body, strict=False):
        hide(node)
    for definition in dags:
        if reader.unseen_calls(_with_body(definition, reader), strict=True):
            hidden.add(definition.dag_id)
    for name, calls in reader.calls.items():  # a task group's body is part of its caller's
        group = reader.kinds[name] == "task_group" and len(calls) == 1
        if group and reader.unseen_calls(reader.functions[name].body, strict=True):
            hide(calls[0])

    values = _FileValues(tree, ev)
    result: dict[str, tuple[list[StaticTask], dict[str, Any]]] = {}
    for definition in dags:
        if definition.dag_id in result:
            continue
        dag_values, why = values.dag_values(definition)
        try:
            dag_args: Any = values.dag_argument(definition, "default_args")
        except Unknown:
            dag_args = None  # every task argument not set on the task is unknown
        mine = [i for i, owner in enumerate(owners) if owner is definition]
        mine.sort(key=lambda i: (read.sites[i].where.lineno, read.sites[i].where.col_offset))
        ids = [read.sites[i].task_id for i in mine]
        if len(set(ids)) != len(ids):
            hidden.add(definition.dag_id)  # the same task_id twice: a loop, or an error
        tasks = []
        for i in mine:
            if dag_args is None:
                task = StaticTask(read.sites[i].task_id)
            else:
                try:
                    task = values.task(read.sites[i], dag_args)
                except Unknown:
                    task = StaticTask(read.sites[i].task_id)
            if read.edges_known:
                task.upstream_task_ids = {read.sites[u].task_id for u, d in read.edges if d == i}
                task.downstream_task_ids = {read.sites[d].task_id for u, d in read.edges if u == i}
            else:
                task._why.update(upstream_task_ids=EDGES_WHY, downstream_task_ids=EDGES_WHY)
            tasks.append(task)
        tasks_why = TASKS_WHY if definition.dag_id in hidden else None
        result[definition.dag_id] = (
            tasks,
            {"values": dag_values, "why": why, "tasks_why": tasks_why},
        )
    return result


def tasks_by_dag(tree: ast.Module, found: Found) -> dict[str, list[StaticTask]]:
    """The tasks with a literal task_id, per dag_id.

    In a file with one DAG, every task is its. With several, a task belongs to the
    DAG it names with ``dag=`` or is defined inside; any other task is left out.
    """
    return {dag_id: tasks for dag_id, (tasks, _kwargs) in read_dags(tree, found).items()}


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
        read = read_dags(tree, found)
        in_file = len({d.dag_id for d in found.dags}) + found.unresolved
        seen: set[str] = set()
        for definition in found.dags:
            if definition.dag_id in seen:
                continue  # the same dag_id twice: Airflow keeps one
            seen.add(definition.dag_id)
            tasks, kwargs = read[definition.dag_id]
            dag = StaticDag(definition.dag_id, shown, tasks, start_date(definition, loc), **kwargs)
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
