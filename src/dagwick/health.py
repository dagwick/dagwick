from __future__ import annotations

import logging
import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

WINDOW_DAYS = 30
RECENT_DAYS = 7
MAX_RUNS = 500
MIN_RUNS_FOR_TREND = 3
TYPICAL_RUNS = 20  # the last successful runs that make "a typical run" for the checks
FINISHED = ("success", "failed")
STRIP_RUNS = 90  # squares in the run strip: three a day over the window, newest kept

# Verdict rules (see ``verdict``).
MIN_RUNS_FOR_VERDICT = 3
BROKEN_STREAK = 2  # this many failed runs in a row, newest first, is "broken"
FLAKY_MIN_FAILED = 2
FLAKY_MIN_PCT = 5  # failed runs as a share of finished runs
FLAKY_RETRY_PCT = 10  # tasks that needed a retry, when no run failed
SLOWER_PCT = 25  # matches the warning on the "Typical run" tile
RECOVERS_SHARE = 0.8
TOP_FAILING_TASKS = 3  # culprit tasks shown in the Run health panel
MAX_FAILED_TASKS = (
    2000  # failed task instances read per DAG (mapped tasks can fail many times per run)
)
TOP_FLAKY_TASKS = 3  # tasks that only succeeded after a retry, shown in the panel
MAX_RETRIED_TASKS = 2000  # retried-then-succeeded task instances read per DAG

Run = tuple[str, datetime | None, datetime | None]

log = logging.getLogger(__name__)


def _state(value: Any) -> str:
    return str(getattr(value, "value", value))


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return max((_utc(end) - _utc(start)).total_seconds(), 0.0)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def summarise(
    runs: Iterable[Run], tasks_finished: int, tasks_retried: int, now: datetime
) -> dict[str, Any]:
    runs = list(runs)
    succeeded = [r for r in runs if r[0] == "success"]
    failed = sum(1 for r in runs if r[0] == "failed")
    recent_since = now - timedelta(days=RECENT_DAYS)
    recent, earlier = [], []
    for _, start, end in succeeded:
        took = _seconds(start, end)
        if took is not None:
            (recent if _utc(end) >= recent_since else earlier).append(took)
    finished = len(succeeded) + failed
    trend = earlier_median = None
    if len(recent) >= MIN_RUNS_FOR_TREND and len(earlier) >= MIN_RUNS_FOR_TREND:
        before = statistics.median(earlier)
        if before > 0:
            trend = round((statistics.median(recent) - before) / before * 100)
            earlier_median = round(before, 1)
    last = runs[0] if runs else None
    return {
        "window_days": WINDOW_DAYS,
        "runs": finished,
        "succeeded": len(succeeded),
        "failed": failed,
        "success_rate": round(len(succeeded) / finished * 100, 1) if finished else None,
        "tasks_finished": tasks_finished,
        "tasks_retried": tasks_retried,
        "retry_rate": round(tasks_retried / tasks_finished * 100, 1) if tasks_finished else None,
        "median_seconds": _median(recent or earlier),
        "duration_trend_pct": trend,
        "earlier_median_seconds": earlier_median,
        "last_state": last[0] if last else None,
        "last_end": _utc(last[2]).isoformat() if last and last[2] else None,
        "truncated": len(runs) >= MAX_RUNS,
    }


def _js_round(value: float) -> int:
    """Round half up, like Math.round in the UI (Python's round goes to even)."""
    return math.floor(value + 0.5)


def duration_text(seconds: float) -> str:
    """Same wording as ``duration`` in the UI: 42 s, 12 min, 1 h 30 min."""
    if seconds < 60:
        return f"{_js_round(seconds)} s"
    if seconds < 3600:
        return f"{_js_round(seconds / 60)} min"
    hours, minutes = int(seconds // 3600), _js_round((seconds % 3600) / 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _ago(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    if hours < 1:
        return f"{max(round(hours * 60), 0)} min ago"
    if hours < 48:
        return f"{round(hours)} h ago"
    return f"{round(hours / 24)} days ago"


def _every(seconds: float) -> str:
    """How often a DAG runs, from its expected interval."""
    hours = seconds / 3600
    if hours < 0.75:
        return f"every {max(round(seconds / 60), 1)} min"
    if hours < 1.5:
        return "hourly"
    if hours < 20:
        return f"every {round(hours)} h"
    if hours < 36:
        return "daily"
    if 5.5 * 24 <= hours < 9 * 24:
        return "weekly"
    return f"every {round(hours / 24)} days"


def _day(when: datetime) -> str:
    return f"{when.day} {when:%b}"


@dataclass(frozen=True)
class Freshness:
    """Is the data fresh? The input to the "Stale" verdict, from ``dagwick.freshness``
    (#149) through ``freshness_input``."""

    last_success: datetime | None
    expected_interval_seconds: float | None
    stale: bool
    missed_runs: int | None = None
    no_schedule_reason: str | None = None  # e.g. "manual": never stale
    is_paused: bool = False


def freshness_input(fresh: dict[str, Any] | None) -> Freshness | None:
    """The verdict's input from what ``dagwick.freshness.assess`` returns; None stays None."""
    if not fresh:
        return None
    last = fresh.get("last_success")
    return Freshness(
        last_success=datetime.fromisoformat(last) if isinstance(last, str) else last,
        expected_interval_seconds=fresh.get("expected_interval_seconds"),
        stale=bool(fresh.get("stale")),
        missed_runs=fresh.get("missed_runs"),
        no_schedule_reason=fresh.get("no_schedule_reason"),
        is_paused=bool(fresh.get("is_paused")),
    )


@dataclass(frozen=True)
class FailingTask:
    """A task that made runs fail. The input to "Broken", "Flaky" and "Last run failed",
    from ``failures`` (#148) through ``failing_input``."""

    task_id: str
    failures: int  # failed runs in the window this task failed in
    share: float  # failures / failed runs in the window, 0..1
    streak_runs: int = 0  # runs of the current failing streak this task failed in


def failing_input(failed: dict[str, Any] | None) -> list[FailingTask]:
    """The verdict's input from what ``failures`` returns (its top tasks)."""
    return [
        FailingTask(
            t["task_id"],
            t["failed_runs"],
            round(t["share_pct"] / 100, 3),
            t.get("streak_runs", 0),
        )
        for t in (failed or {}).get("failing_tasks") or []
    ]


def _in_streak(tasks: Sequence[FailingTask], streak: int) -> list[FailingTask]:
    """The tasks behind the newest ``streak`` failed runs, with their share of those."""
    return [
        FailingTask(t.task_id, t.streak_runs, t.streak_runs / streak, t.streak_runs)
        for t in tasks
        if t.streak_runs
    ]


def _in_task(tasks: Sequence[FailingTask], almost: float = 0.8, mostly: float = 0.5) -> str:
    """Where runs fail: " in `x`" when one task explains it, "" when none stands out."""
    if not tasks:
        return ""
    top = max(tasks, key=lambda t: t.share)
    if top.share >= 1:
        return f" in `{top.task_id}`"
    if top.share >= almost:
        return f" almost always in `{top.task_id}`"
    if top.share >= mostly:
        return f" mostly in `{top.task_id}`"
    return ""


def verdict(
    runs: Sequence[dict[str, Any]],
    summary: dict[str, Any],
    now: datetime,
    freshness: Freshness | None = None,
    failing: Sequence[FailingTask] = (),
) -> dict[str, str]:
    """One sentence that says what the run health numbers mean.

    ``runs`` are the finished runs in the window, newest first, each with ``state`` and
    ``end``. ``summary`` is what ``summarise`` returns for the same runs.
    ``freshness`` comes from the schedule (#149, ``freshness_input``); without it there
    is no "Stale" verdict. ``failing`` are the tasks behind the failed runs (#148,
    ``failing_input``); without them the sentences name no task.
    The first rule that matches wins: not enough runs, broken, stale, flaky, last run
    failed, getting slower, healthy. Task names are wrapped in backticks; the UI
    shows them as code.
    """
    finished = len(runs)
    if finished < MIN_RUNS_FOR_VERDICT:
        plural = "" if finished == 1 else "s"
        return {
            "kind": "not_enough",
            "label": "Not enough runs",
            "text": f"{finished} finished run{plural} in the last {WINDOW_DAYS} days; "
            f"a verdict needs at least {MIN_RUNS_FOR_VERDICT}.",
        }

    streak = next((i for i, r in enumerate(runs) if r["state"] != "failed"), finished)
    if streak >= BROKEN_STREAK:
        broken = runs[:streak]
        where = _in_task(_in_streak(failing, streak))
        since = _utc(broken[-1]["end"])
        what = (
            f"all {streak} runs in the last {WINDOW_DAYS} days failed"
            if streak == finished
            else f"the last {streak} runs failed"
        )
        return {
            "kind": "broken",
            "label": f"Broken since {_day(since)}" if since else "Broken",
            "text": f"{what}{where}.",
        }

    fresh = freshness
    if fresh and fresh.stale and fresh.last_success and not fresh.no_schedule_reason:
        text = f"last success {_ago(now - _utc(fresh.last_success))}"
        if fresh.expected_interval_seconds:
            text += f"; it runs {_every(fresh.expected_interval_seconds)}"
        if fresh.is_paused:
            text += "; the DAG is paused"
        return {"kind": "stale", "label": "Stale", "text": f"{text}."}

    failed_at = [i for i, r in enumerate(runs) if r["state"] == "failed"]
    if len(failed_at) >= FLAKY_MIN_FAILED and len(failed_at) * 100 / finished >= FLAKY_MIN_PCT:
        one_in = round(finished / len(failed_at))
        rate = (
            f"fails about 1 run in {one_in}"
            if one_in >= 2
            else f"fails {len(failed_at)} of {finished} runs"
        )
        where = _in_task(failing)
        followed = [i for i in failed_at if i > 0]
        recovered = sum(1 for i in followed if runs[i - 1]["state"] == "success")
        recovers = bool(followed) and recovered / len(followed) >= RECOVERS_SHARE
        if where and recovers:
            text = f"{rate},{where}, and recovers on the next run."
        elif recovers:
            text = f"{rate} and recovers on the next run."
        else:
            text = f"{rate}{where}."
        return {"kind": "flaky", "label": "Flaky", "text": text}

    if streak == 1:
        where = _in_task(_in_streak(failing, 1))
        before = finished - 1
        ok = sum(1 for r in runs[1:] if r["state"] == "success")
        rest = (
            f"all {before} runs before it succeeded"
            if ok == before
            else f"{ok} of {before} runs before it succeeded"
        )
        return {"kind": "failed", "label": "Last run failed", "text": f"it failed{where}; {rest}."}

    retry = summary.get("retry_rate")
    if retry is not None and retry >= FLAKY_RETRY_PCT:
        return {
            "kind": "flaky",
            "label": "Flaky",
            "text": f"runs succeed, but {retry:g}% of tasks needed a retry to get there.",
        }

    now_s, before_s = summary.get("median_seconds"), summary.get("earlier_median_seconds")
    trend = summary.get("duration_trend_pct")
    if trend is not None and trend >= SLOWER_PCT and now_s and before_s:
        return {
            "kind": "slower",
            "label": "Getting slower",
            "text": f"about {duration_text(now_s)} now, up from {duration_text(before_s)} "
            f"before this week.",
        }

    succeeded = finished - len(failed_at)
    text = f"{succeeded} of {finished} runs succeeded"
    if now_s:
        pace = (
            "typically" if trend is None else "getting faster at" if trend <= -10 else "steady at"
        )
        text += f", {pace} about {duration_text(now_s)}"
    return {"kind": "healthy", "label": "Healthy", "text": f"{text}."}


def run_strip(runs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest STRIP_RUNS runs, oldest first, for the strip at the top of the panel."""
    return [
        {
            "run_id": r["run_id"],
            "state": r["state"],
            "end": _utc(r["end"]).isoformat() if r["end"] else None,
            "failed_task": r.get("failed_task"),
            "flaky": bool(r.get("flaky")),
        }
        for r in reversed(runs[:STRIP_RUNS])
    ]


def describe(
    runs: Sequence[dict[str, Any]],
    tasks_finished: int,
    tasks_retried: int,
    now: datetime,
    fresh: dict[str, Any] | None = None,
    failed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``summarise`` plus the verdict and the run strip, from runs newest first.

    Each run has ``run_id``, ``state``, ``start``, ``end`` and ``failed_task`` (for
    the strip). ``fresh`` is the DAG's freshness from ``dagwick.freshness`` and
    ``failed`` what ``failures`` returns; either may be None when unknown.
    """
    summary = summarise(
        [(r["state"], r["start"], r["end"]) for r in runs], tasks_finished, tasks_retried, now
    )
    return {
        **summary,
        "verdict": verdict(
            runs,
            summary,
            now,
            freshness=freshness_input(fresh),
            failing=failing_input(failed),
        ),
        "strip": run_strip(runs),
    }


def failures(
    runs: Iterable[tuple[str, str, datetime | None]],
    failed_tasks: Iterable[tuple[str, str, int | None, int | None, datetime | None]],
) -> dict[str, Any]:
    """Which tasks make the DAG fail, and whether it is failing right now.

    ``runs`` are ``(run_id, state, end_date)``, newest first. ``failed_tasks`` are
    ``(run_id, task_id, map_index, try_number, end_date)`` for task instances that
    ended ``failed`` (never ``upstream_failed``). Only failed runs in ``runs`` count.
    A mapped task that fails in several map indexes still counts once per run.
    """
    runs = list(runs)
    failed_runs = [run_id for run_id, state, _ in runs if state == "failed"]
    failed_set = set(failed_runs)
    streak_runs: list[str] = []
    for run_id, state, _ in runs:
        if state != "failed":
            break
        streak_runs.append(run_id)
    streak_set = set(streak_runs)

    tasks: dict[str, dict[str, Any]] = {}
    for run_id, task_id, map_index, try_number, end in failed_tasks:
        if run_id not in failed_set:
            continue
        t = tasks.setdefault(task_id, {"runs": set(), "latest": None})
        t["runs"].add(run_id)
        end = _utc(end)
        latest = t["latest"]
        if latest is None or (end is not None and (latest[0] is None or end > latest[0])):
            t["latest"] = (end, run_id, map_index, try_number)

    def entry(task_id: str, t: dict[str, Any]) -> dict[str, Any]:
        end, run_id, map_index, try_number = t["latest"]
        return {
            "task_id": task_id,
            "failed_runs": len(t["runs"]),
            "share_pct": round(len(t["runs"]) / len(failed_runs) * 100, 1),
            "streak_runs": len(t["runs"] & streak_set),
            "last_failed": end.isoformat() if end else None,
            "last_run_id": run_id,
            "last_map_index": map_index if map_index is not None and map_index >= 0 else None,
            "last_try_number": try_number,
        }

    def rank(e: dict[str, Any]) -> tuple[int, int, float, str]:
        newest = tasks[e["task_id"]]["latest"][0]
        return (
            -e["failed_runs"],
            -e["streak_runs"],
            -(newest.timestamp() if newest else 0.0),
            e["task_id"],
        )

    ranked = sorted((entry(task_id, t) for task_id, t in tasks.items()), key=rank)
    since = _utc(runs[len(streak_runs) - 1][2]) if streak_runs else None
    return {
        "failing_tasks": ranked[:TOP_FAILING_TASKS],
        "failing_tasks_total": len(ranked),
        "failing_streak": (
            {"runs": len(streak_runs), "since": since.isoformat() if since else None}
            if streak_runs
            else None
        ),
    }


def flakiness(
    runs: Iterable[tuple[str, str, Any]],
    retried: Iterable[tuple[str, str, int | None, int | None, datetime | None]],
) -> dict[str, Any]:
    """Which tasks only succeed after a retry, and which failed runs were flaky.

    ``runs`` are ``(run_id, state, version)`` for the finished runs in the window, newest
    first; ``version`` is the DAG version the run was created with (None when unknown).
    ``retried`` are ``(run_id, task_id, map_index, try_number, end_date)`` for task
    instances that ended ``success`` on a try after the first. Only runs in ``runs``
    count, and a mapped task counts once per run. The log link points at the try
    before the success, the one that failed.

    A failed run is a "flaky run" when the next run succeeded with the same DAG
    version: nothing in the code changed, yet it passed.
    """
    runs = list(runs)
    finished = {run_id for run_id, _, _ in runs}
    tasks: dict[str, dict[str, Any]] = {}
    for run_id, task_id, map_index, try_number, end in retried:
        if run_id not in finished:
            continue
        t = tasks.setdefault(task_id, {"runs": set(), "latest": None})
        t["runs"].add(run_id)
        end = _utc(end)
        latest = t["latest"]
        if latest is None or (end is not None and (latest[0] is None or end > latest[0])):
            t["latest"] = (end, run_id, map_index, try_number)

    def entry(task_id: str, t: dict[str, Any]) -> dict[str, Any]:
        end, run_id, map_index, try_number = t["latest"]
        return {
            "task_id": task_id,
            "retried_runs": len(t["runs"]),
            "share_pct": round(len(t["runs"]) / len(runs) * 100, 1),
            "last_retried": end.isoformat() if end else None,
            "last_run_id": run_id,
            "last_map_index": map_index if map_index is not None and map_index >= 0 else None,
            "failed_try_number": try_number - 1 if try_number and try_number > 1 else None,
        }

    def rank(e: dict[str, Any]) -> tuple[int, float, str]:
        newest = tasks[e["task_id"]]["latest"][0]
        return (-e["retried_runs"], -(newest.timestamp() if newest else 0.0), e["task_id"])

    ranked = sorted((entry(task_id, t) for task_id, t in tasks.items()), key=rank)
    flaky_runs = [
        run_id
        for i, (run_id, state, version) in enumerate(runs)
        if i > 0 and state == "failed" and runs[i - 1][1] == "success" and runs[i - 1][2] == version
    ]
    return {
        "flaky_tasks": ranked[:TOP_FLAKY_TASKS],
        "flaky_tasks_total": len(ranked),
        "flaky_runs": flaky_runs,
    }


def median_seconds(
    runs: Iterable[tuple[str, datetime | None, datetime | None]],
) -> dict[str, float]:
    """dag_id -> median duration of the given ``(dag_id, start, end)`` runs, in seconds."""
    durations: dict[str, list[float]] = {}
    for dag_id, start, end in runs:
        took = _seconds(start, end)
        if took is not None:
            durations.setdefault(dag_id, []).append(took)
    return {dag_id: _median(values) for dag_id, values in durations.items()}


def typical_run_seconds(dag_ids: list[str], now: datetime | None = None) -> dict[str, float]:
    """The median duration of each DAG's last TYPICAL_RUNS successful runs in the window.

    One query for the whole fleet: a window function keeps at most TYPICAL_RUNS rows
    per DAG, so DAGs that run every few minutes don't bring back thousands of rows.
    DAGs without a successful run in the window are left out.
    """
    from airflow.models.dagrun import DagRun
    from airflow.utils.session import create_session
    from sqlalchemy import func, select

    if not dag_ids:
        return {}
    since = (now or datetime.now(timezone.utc)) - timedelta(days=WINDOW_DAYS)
    ranked = (
        select(
            DagRun.dag_id,
            DagRun.start_date,
            DagRun.end_date,
            func.row_number()
            .over(partition_by=DagRun.dag_id, order_by=DagRun.end_date.desc())
            .label("n"),
        )
        .where(DagRun.dag_id.in_(dag_ids), DagRun.state == "success", DagRun.end_date >= since)
        .subquery()
    )
    with create_session() as session:
        rows = session.execute(
            select(ranked.c.dag_id, ranked.c.start_date, ranked.c.end_date).where(
                ranked.c.n <= TYPICAL_RUNS
            )
        ).all()
    return median_seconds(rows)


def success_rate(succeeded: int, failed: int) -> float | None:
    finished = succeeded + failed
    return round(succeeded / finished * 100, 1) if finished else None


def _first_failed(
    failed_tasks: Iterable[tuple[str, str, int | None, int | None, datetime | None]],
) -> dict[str, str]:
    """run_id -> the task that failed first in it, for the run strip's labels."""
    first: dict[str, tuple[datetime | None, str]] = {}
    for run_id, task_id, _, _, end in failed_tasks:
        end = _utc(end)
        seen = first.get(run_id)
        if seen is None or (end is not None and (seen[0] is None or end < seen[0])):
            first[run_id] = (end, task_id)
    return {run_id: task_id for run_id, (_, task_id) in first.items()}


def _version_column(dag_run: Any) -> Any:
    """The DAG version a run was created with: ``created_dag_version_id`` on Airflow 3.1+,
    ``dag_version_id`` before it, else a NULL so every run looks the same."""
    from sqlalchemy import literal, null

    for name in ("created_dag_version_id", "dag_version_id"):
        column = getattr(dag_run, name, None)
        if column is not None:
            return column
    return literal(null())


def dag_health(dag_id: str, now: datetime | None = None) -> dict[str, Any]:
    from airflow.models.dagrun import DagRun
    from airflow.models.taskinstance import TaskInstance
    from airflow.utils.session import create_session
    from sqlalchemy import and_, case, func, select

    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=WINDOW_DAYS)
    version = _version_column(DagRun)
    with create_session() as session:
        rows = session.execute(
            select(DagRun.run_id, DagRun.state, DagRun.start_date, DagRun.end_date, version)
            .where(
                DagRun.dag_id == dag_id,
                DagRun.state.in_(FINISHED),
                DagRun.end_date >= since,
            )
            .order_by(DagRun.end_date.desc())
            .limit(MAX_RUNS)
        ).all()
        runs = [
            {"run_id": run_id, "state": _state(state), "start": start, "end": end, "version": v}
            for run_id, state, start, end, v in rows
        ]
        tasks_finished, tasks_retried = session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(case((TaskInstance.try_number > 1, 1), else_=0)), 0),
            ).where(
                TaskInstance.dag_id == dag_id,
                TaskInstance.state.in_(FINISHED),
                TaskInstance.end_date >= since,
            )
        ).one()
        failed_tasks = session.execute(
            select(
                TaskInstance.run_id,
                TaskInstance.task_id,
                TaskInstance.map_index,
                TaskInstance.try_number,
                TaskInstance.end_date,
            )
            .join(
                DagRun,
                and_(DagRun.dag_id == TaskInstance.dag_id, DagRun.run_id == TaskInstance.run_id),
            )
            .where(
                TaskInstance.dag_id == dag_id,
                TaskInstance.state == "failed",
                DagRun.state == "failed",
                DagRun.end_date >= since,
            )
            .order_by(TaskInstance.end_date.desc())
            .limit(MAX_FAILED_TASKS)
        ).all()
        retried = session.execute(
            select(
                TaskInstance.run_id,
                TaskInstance.task_id,
                TaskInstance.map_index,
                TaskInstance.try_number,
                TaskInstance.end_date,
            )
            .where(
                TaskInstance.dag_id == dag_id,
                TaskInstance.state == "success",
                TaskInstance.try_number > 1,
                TaskInstance.end_date >= since,
            )
            .order_by(TaskInstance.end_date.desc())
            .limit(MAX_RETRIED_TASKS)
        ).all()
    failed = failures([(r["run_id"], r["state"], r["end"]) for r in runs], failed_tasks)
    flaky = flakiness([(r["run_id"], r["state"], r["version"]) for r in runs], retried)
    first_failed = _first_failed(failed_tasks)
    flaky_runs = set(flaky["flaky_runs"])
    for r in runs:
        r["failed_task"] = first_failed.get(r["run_id"])
        r["flaky"] = r["run_id"] in flaky_runs
    fresh = freshness(dag_id, now)
    result = describe(runs, int(tasks_finished), int(tasks_retried), now, fresh, failed)
    result.update(failed)
    result.update(flaky_tasks=flaky["flaky_tasks"], flaky_tasks_total=flaky["flaky_tasks_total"])
    result["flaky_runs"] = len(flaky_runs)
    result["freshness"] = fresh
    return result


def freshness(dag_id: str, now: datetime) -> dict[str, Any] | None:
    """Freshness (see ``dagwick.freshness``), or None when it cannot be read.

    A timetable we cannot read must not hide the rest of the panel, so errors are
    logged and the panel shows the other numbers.
    """
    from airflow.models.serialized_dag import SerializedDagModel

    from dagwick.freshness import dag_freshness

    try:
        sdm = SerializedDagModel.get(dag_id)
        return dag_freshness(dag_id, getattr(sdm, "data", None), now)
    except Exception:
        log.exception("dagwick: could not read freshness for DAG %s", dag_id)
        return None


def fleet_success(dag_ids: list[str], now: datetime | None = None) -> dict[str, dict[str, Any]]:
    from airflow.models.dagrun import DagRun
    from airflow.utils.session import create_session
    from sqlalchemy import func, select

    since = (now or datetime.now(timezone.utc)) - timedelta(days=WINDOW_DAYS)
    counts: dict[str, dict[str, int]] = {}
    with create_session() as session:
        for dag_id, state, n in session.execute(
            select(DagRun.dag_id, DagRun.state, func.count())
            .where(
                DagRun.dag_id.in_(dag_ids),
                DagRun.state.in_(FINISHED),
                DagRun.end_date >= since,
            )
            .group_by(DagRun.dag_id, DagRun.state)
        ).all():
            counts.setdefault(dag_id, {})[_state(state)] = int(n)
    return {
        dag_id: {
            "runs": c.get("success", 0) + c.get("failed", 0),
            "success_rate": success_rate(c.get("success", 0), c.get("failed", 0)),
        }
        for dag_id, c in counts.items()
    }
