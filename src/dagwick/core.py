"""Check registry and scoring engine.

A *check* is a function that receives a DAG (normally the serialized DAG read
from the metadata database) and returns a :class:`Finding`. Checks are
registered with the :func:`check` decorator, either inside this package or in
any third-party package (a *check pack*) that exposes a ``dagwick.checks`` entry
point.

The check interface that packs can rely on is ``check``, ``Finding``,
``Status``, ``Category`` and ``Context``, all importable from ``dagwick``.
Everything else in this module (``CheckSpec``, ``CheckResult``, the registry,
``score_dag``'s report layout) is internal and may change before 1.0. See
docs/checks.md, "Write a check pack".
"""

from __future__ import annotations

import functools
import inspect
import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from enum import Enum
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any, NamedTuple

from dagwick.settings import DEFAULT_GRADES, Scoring

if TYPE_CHECKING:
    from dagwick.acknowledge import Ack

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "dagwick.checks"
BUILTIN_PACK = "dagwick"


class Status(str, Enum):  # str mixin: StrEnum needs Python 3.11
    PASS = "pass"  # noqa: S105 - a check status, not a password
    WARN = "warn"  # half the points: works, but could be better
    FAIL = "fail"
    SKIP = "skip"  # check does not apply to this DAG; excluded from the score
    ACK = "ack"  # broken on purpose, with a reason in the DAG file; excluded from the score


class Category(str, Enum):
    RELIABILITY = "reliability"
    SCHEDULING = "scheduling"
    OBSERVABILITY = "observability"
    OWNERSHIP = "ownership"
    STRUCTURE = "structure"
    PERFORMANCE = "performance"
    SECURITY = "security"


STATUS_CREDIT = {Status.PASS: 1.0, Status.WARN: 0.5, Status.FAIL: 0.0}

# Filtering check lists by status (#206): the statuses, plus "ack_expired" for a check
# whose ack ended (its status is fail or warn again).
ACK_EXPIRED = "ack_expired"
STATUS_FILTERS = (*(s.value for s in Status), ACK_EXPIRED)
ACKS = frozenset({Status.ACK.value, ACK_EXPIRED})  # acknowledged, or the ack expired


def parse_statuses(values: Iterable[str] | None) -> frozenset[str]:
    """The statuses asked for, from values like ``["ack", "fail,warn"]``.

    Raises ``ValueError`` naming an unknown status. Empty means no filter.
    """
    wanted = {v.strip().lower() for value in values or () for v in value.split(",") if v.strip()}
    unknown = sorted(wanted - set(STATUS_FILTERS))
    if unknown:
        raise ValueError(
            f"unknown status {', '.join(unknown)}; use one of {', '.join(STATUS_FILTERS)}"
        )
    return frozenset(wanted)


def check_has_status(check: Mapping[str, Any], statuses: Iterable[str]) -> bool:
    """Whether a check result (a report's ``checks`` entry) has one of ``statuses``."""
    statuses = set(statuses)
    return check["status"] in statuses or (ACK_EXPIRED in statuses and bool(check.get(ACK_EXPIRED)))


def only_statuses(report: dict[str, Any], statuses: Iterable[str]) -> dict[str, Any]:
    """A copy of a report whose ``checks`` keep only ``statuses``; the score is unchanged."""
    statuses = frozenset(statuses)
    if not statuses:
        return report
    return {**report, "checks": [c for c in report["checks"] if check_has_status(c, statuses)]}


def dag_has_status(report: Mapping[str, Any], statuses: Iterable[str]) -> bool:
    """Whether a report or fleet entry has a check with one of ``statuses``, from its counts."""
    counts = report.get("counts", {})
    return any(
        report.get("expired_acks", 0) > 0 if s == ACK_EXPIRED else counts.get(s, 0) > 0
        for s in statuses
    )


# Why a check is SKIP in static mode when the DAG file doesn't show what it needs.
NOT_VISIBLE = (
    "Not visible in the source (set outside this file, or computed when the file is parsed)."
)


class NotVisible(Exception):
    """Static mode: the DAG file doesn't show this value.

    Raised by the static stand-in for a DAG (``dagwick.static``) when a check asks for
    something it can't read from the source. Not an ``AttributeError`` on purpose, so
    ``getattr(dag, name, default)`` can't turn "unknown" into the default. ``why`` says
    why the value isn't known, when there is more to say than :data:`NOT_VISIBLE`.
    """

    def __init__(self, name: str, why: str | None = None) -> None:
        super().__init__(name)
        self.why = why


@dataclass(frozen=True)
class Finding:
    """What a check function returns.

    ``items`` names what is affected (usually task_ids) so the UI can point at it.
    ``line`` is the line of the DAG file where the fix goes (1-based), when the
    check knows it. Leave it ``None`` and Dagwick finds the line itself.
    """

    status: Status
    message: str
    items: tuple[str, ...] = ()
    line: int | None = None


@dataclass(frozen=True)
class Context:
    """Facts about a DAG that are not on the DAG object itself.

    A check receives it if its function takes a second parameter:
    ``def my_check(dag, context): ...``. ``None`` means "unknown".
    """

    dags_in_file: int | None = None
    source: str | None = field(default=None, repr=False)
    parse_seconds: float | None = None
    sensor_tasks: tuple[str, ...] | None = None
    sensor_runs: dict[str, tuple[float | None, bool]] | None = None
    default_deferrable: bool = False
    typical_run_seconds: float | None = None  # median of the DAG's recent successful runs
    today: date | None = None  # the date acks expire against; None: today
    # Static mode (dagwick check --static): the DAG is a stand-in read from the source
    # with ast, never imported. A check that can't judge it from the source returns SKIP.
    static: bool = False


@dataclass(frozen=True)
class CheckSpec:
    id: str
    title: str
    category: Category
    weight: int
    fix: str
    func: Callable[..., Finding] = field(compare=False, repr=False)
    example: str = ""
    wants_context: bool = False
    acknowledgeable: bool = False
    ack_hint: str = ""
    pack: str = BUILTIN_PACK  # the distribution that registered the check
    why: str = ""  # the failure the check prevents (dagwick explain, docs, DAG tab)
    bad: str = ""  # code that breaks the check; ``example`` shows the fix
    ack_when: str = ""  # when breaking the check on purpose is fine
    code: str = ""  # the rule code, e.g. DW101; a check pack's check uses its id


@dataclass(frozen=True)
class CheckResult:
    id: str
    title: str
    category: str
    weight: int
    status: str
    message: str
    fix: str
    points: float
    items: list[str]
    example: str
    # Why the DAG breaks this check on purpose: status "ack", or an expired ack's reason.
    ack_reason: str = ""
    ack_note: str = ""  # why a "# dagwick: ack" comment for this check was ignored
    ack_until: str = ""  # the last day the ack counts (YYYY-MM-DD), when it has one
    ack_expired: str = ""  # the date an expired ack ended; the check counts again
    pack: str = BUILTIN_PACK  # the distribution that registered the check
    why: str = ""  # why the check matters; set only when the check needs work
    code: str = ""  # the rule code, e.g. DW101
    line: int | None = None  # where in the DAG file to look; set only when the check needs work


_REGISTRY: dict[str, CheckSpec] = {}
_plugins_loaded = False
_plugins_lock = threading.RLock()  # one thread imports the packs; the others wait
_loading_pack: str | None = None  # set while an entry point is being imported


def _pack_for(module: str) -> str:
    """The pack a check belongs to: the entry point being loaded, else its module."""
    if _loading_pack:
        return _loading_pack
    top = module.split(".")[0]
    return BUILTIN_PACK if top == "dagwick" else top


def check(
    *,
    id: str,
    title: str,
    category: Category,
    weight: int,
    fix: str,
    example: str = "",
    acknowledgeable: bool = False,
    ack_hint: str = "",
    why: str = "",
    bad: str = "",
    ack_when: str = "",
    code: str = "",
) -> Callable[[Callable[[Any], Finding]], Callable[[Any], Finding]]:
    """Register a DAG check.

    ``fix`` is a short, actionable hint shown when the check does not pass;
    ``example`` is an optional code snippet showing the fix.
    ``acknowledgeable`` lets a DAG mark the check as broken on purpose with a
    ``# dagwick: ack <id> -- <reason>`` comment; only allow it where there is a
    legitimate reason to break the check. ``ack_hint`` says what the reason must
    explain (for example where failures are alerted instead).
    ``why`` explains the failure the check prevents, ``bad`` is code that breaks
    it, and ``ack_when`` says when breaking it on purpose is fine. They are shown
    by ``dagwick explain``, in the docs and in the DAG tab; all three are optional.
    ``code`` is the short rule code ``dagwick check`` prints, selects and ignores (for
    example ``DW101``); it defaults to the check's ``id``.
    A check function takes the DAG, and optionally a :class:`Context` as a
    second parameter.
    Re-registering the same ``id`` replaces the previous check, which lets a
    deployment override a built-in rule.
    """
    if weight <= 0:
        raise ValueError(f"check {id!r}: weight must be positive")

    def decorator(func: Callable[..., Finding]) -> Callable[..., Finding]:
        wants_context = len(inspect.signature(func).parameters) >= 2
        _REGISTRY[id] = CheckSpec(
            id,
            title,
            category,
            weight,
            fix,
            func,
            example,
            wants_context,
            acknowledgeable or bool(ack_hint),
            ack_hint,
            _pack_for(func.__module__),
            why,
            bad,
            ack_when,
            code or id,
        )
        return func

    return decorator


def load_plugin_checks() -> None:
    """Import every module advertised under the ``dagwick.checks`` entry point.

    A pack that fails to import is logged and skipped; the other checks still run.
    """
    global _plugins_loaded, _loading_pack
    if _plugins_loaded:
        return
    # Without the lock, a second request arriving while the packs import would see
    # "loaded", score with only part of the checks, and cache that score.
    with _plugins_lock:
        if _plugins_loaded or _loading_pack is not None:
            return  # loaded meanwhile, or a pack's import called back into us
        try:
            for ep in entry_points(group=ENTRY_POINT_GROUP):
                dist = getattr(ep, "dist", None)
                _loading_pack = getattr(dist, "name", None) or ep.name
                try:
                    ep.load()
                except Exception:
                    log.exception("Failed to load dagwick checks from entry point %s", ep.name)
                finally:
                    _loading_pack = None
        finally:
            _plugins_loaded = True


def registered_checks() -> list[CheckSpec]:
    from dagwick import checks as _builtin  # noqa: F401  (registers built-ins)

    load_plugin_checks()
    return list(_REGISTRY.values())


def grade_for(score: float, grades: tuple[tuple[str, float], ...] = DEFAULT_GRADES) -> str:
    for grade, threshold in grades:
        if score >= threshold:
            return grade
    return "F"


_warned_unknown: set[str] = set()


def _configured_checks(scoring: Scoring) -> list[tuple[CheckSpec, int]]:
    """The checks that count under ``scoring``, each with its effective weight."""
    specs = registered_checks()
    unknown = (set(scoring.disabled) | set(scoring.weights)) - {s.id for s in specs}
    if unknown - _warned_unknown:
        log.warning("dagwick: [dagwick] settings name unknown check ids %s", sorted(unknown))
        _warned_unknown.update(unknown)
    return [
        (spec, scoring.weights.get(spec.id, spec.weight))
        for spec in specs
        if spec.id not in scoring.disabled
    ]


def _run_one(spec: CheckSpec, dag: Any, context: Context) -> Finding:
    try:
        finding = spec.func(dag, context) if spec.wants_context else spec.func(dag)
    except NotVisible as unknown:
        return Finding(Status.SKIP, unknown.why or NOT_VISIBLE)
    except Exception:
        if context.static:  # the stand-in lacks what the check needs: unknown, not broken
            log.debug("dagwick check %s can't run statically", spec.id, exc_info=True)
            return Finding(Status.SKIP, NOT_VISIBLE)
        log.exception("dagwick check %s crashed on DAG %s", spec.id, getattr(dag, "dag_id", "?"))
        return Finding(Status.SKIP, "This check could not run on this DAG.")
    if not isinstance(finding, Finding):
        log.error("dagwick check %s returned %r instead of a Finding", spec.id, type(finding))
        return Finding(Status.SKIP, "This check returned an invalid result.")
    return finding


class _AckOutcome(NamedTuple):
    status: Status
    reason: str = ""
    note: str = ""
    until: str = ""
    expired: str = ""


def _acknowledge(
    spec: CheckSpec, status: Status, acks: Mapping[str, Ack], today: date
) -> _AckOutcome:
    """Apply a ``# dagwick: ack`` comment to a check's status."""
    ack = acks.get(spec.id)
    if ack is None or status not in (Status.FAIL, Status.WARN):
        return _AckOutcome(status)
    if not spec.acknowledgeable:
        return _AckOutcome(
            status, note="This check can't be acknowledged, so the dagwick: ack comment is ignored."
        )
    if not ack.reason:
        need = spec.ack_hint or "why this DAG breaks the check on purpose"
        return _AckOutcome(
            status,
            note=f"The dagwick: ack comment is ignored: add a reason after -- that says {need}.",
        )
    if ack.until is not None and ack.expired(today):
        ended = ack.until.isoformat()
        return _AckOutcome(
            status,
            ack.reason,  # kept, so the expired ack can be reviewed
            note=(
                f"Ack expired on {ended}, so this check counts again. Fix it, or move "
                "the until date if the reason still holds."
            ),
            expired=ended,
        )
    note = ""
    if ack.bad_dates:
        note = (
            f"'until {ack.bad_dates[0]}' is not a date like 2027-03-01, "
            "so this ack has no end date."
        )
    until = ack.until.isoformat() if ack.until else ""
    return _AckOutcome(Status.ACK, ack.reason, note, until)


def _given_line(finding: Finding) -> int | None:
    """``finding.line`` when it is a usable line number (packs may return anything)."""
    line = finding.line
    return line if isinstance(line, int) and not isinstance(line, bool) and line > 0 else None


@functools.lru_cache(maxsize=64)
def _locator(source: str) -> Any:
    """One file's :class:`dagwick.lint.Locator`, shared by the DAGs it defines: it only
    reads the file, and building it walks the whole file."""
    from dagwick.lint import Locator

    return Locator(source)


def _locate(dag_id: str, results: list[CheckResult], source: str) -> list[CheckResult]:
    """Fill ``line`` on the checks that need work and don't name a line themselves.

    The line is the first place ``dagwick check`` reports for the check, found in the
    source with ``ast`` (never run).
    """
    from dagwick.lint import diagnostics

    pending = [r for r in results if r.line is None and r.status in ("fail", "warn")]
    if not pending:
        return results
    report = {"dag_id": dag_id, "checks": [asdict(r) for r in pending]}
    first: dict[str, int] = {}
    for d in diagnostics(report, _locator(source), {}):
        first[d.check_id] = min(d.line, first.get(d.check_id, d.line))
    return [replace(r, line=first[r.id]) if r.id in first else r for r in results]


def score_dag(
    dag: Any, context: Context | None = None, scoring: Scoring | None = None
) -> dict[str, Any]:
    """Score a DAG. ``scoring`` defaults to the ``[dagwick]`` settings in airflow.cfg."""
    from dagwick.acknowledge import ack_comments
    from dagwick.settings import scoring as configured_scoring

    scoring = scoring if scoring is not None else configured_scoring()
    context = context or Context()
    acks = ack_comments(context.source) if context.source else {}
    today = context.today or date.today()
    results: list[CheckResult] = []
    earned = 0.0
    possible = 0
    for spec, weight in _configured_checks(scoring):
        finding = _run_one(spec, dag, context)
        ack = _acknowledge(spec, finding.status, acks, today)
        status = ack.status
        points = 0.0
        needs_work = status in (Status.FAIL, Status.WARN)
        if status not in (Status.SKIP, Status.ACK):
            possible += weight
            points = weight * STATUS_CREDIT[status]
            earned += points
        results.append(
            CheckResult(
                id=spec.id,
                title=spec.title,
                category=spec.category.value,
                weight=weight,
                status=status.value,
                message=finding.message,
                fix=spec.fix if needs_work else "",
                points=points,
                items=list(finding.items) if needs_work else [],
                example=spec.example if needs_work else "",
                ack_reason=ack.reason,
                ack_note=ack.note,
                ack_until=ack.until,
                ack_expired=ack.expired,
                pack=spec.pack,
                why=spec.why if needs_work else "",
                code=spec.code,
                line=_given_line(finding) if needs_work else None,
            )
        )
    if context.source:
        results = _locate(dag.dag_id, results, context.source)

    score = round(earned / possible * 100, 1) if possible else 0.0
    counts = {s.value: sum(r.status == s.value for r in results) for s in Status}
    return {
        "dag_id": dag.dag_id,
        "score": score,
        "grade": grade_for(score, scoring.grades),
        "points": round(earned, 1),
        "max_points": possible,
        "counts": counts,
        "expired_acks": sum(bool(r.ack_expired) for r in results),
        "checks": [asdict(r) for r in results],
    }
