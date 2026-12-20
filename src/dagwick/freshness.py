"""Is the data fresh? The last successful run against the schedule (issue #149).

Airflow 3 removed SLAs, so a DAG that silently stops delivering goes unnoticed. This
module reads the expected interval from the *serialized* timetable (no DAG code runs),
compares it with the last successful run, and counts expected runs that never ran.

The schedule is read from the plain serialized dict, so it works without importing
the timetable classes. Cron and timedelta schedules are understood, including the
common Airflow 3 timetables; anything else gets a "no schedule" reason instead of a
false alarm. Read-only, bounded queries; not part of the score.
"""

from __future__ import annotations

import functools
import itertools
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

WINDOW_DAYS = 30  # same window as the rest of Run health
STALE_INTERVALS = 2  # stale once the last success is more than this many intervals old
MAX_EXPECTED = 2000  # expected runs we enumerate at most; frequent schedules check less time

# Approximate lengths for calendar deltas (relativedelta months and years).
_MONTH = 30.44 * 86400
_YEAR = 365.25 * 86400

# Timetables without a schedule to measure against, by class name.
NO_SCHEDULE = {
    "NullTimetable": "manual",
    "PartitionedAtRuntime": "manual",
    "OnceTimetable": "once",
    "ContinuousTimetable": "continuous",
    "AssetTriggeredTimetable": "assets",
    "PartitionedAssetTimetable": "assets",
    "DatasetTriggeredTimetable": "assets",
}


@dataclass(frozen=True)
class Schedule:
    """What a timetable expects: cron expressions or a fixed delta (in seconds)."""

    crons: tuple[str, ...] = ()
    delta_seconds: float | None = None
    calendar: bool = False  # the delta has months or years, so its length is approximate
    tz: tzinfo = timezone.utc


def _tz(value: Any) -> tzinfo:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return timezone(timedelta(seconds=value))
    if isinstance(value, str) and value:
        if value.upper() == "UTC":
            return timezone.utc
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(value)
        except Exception:
            return timezone.utc
    return timezone.utc


def _delta_seconds(value: Any) -> tuple[float | None, bool]:
    """Seconds in a serialized timedelta (a number) or relativedelta (a dict)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (float(value), False) if value > 0 else (None, False)
    if isinstance(value, dict):
        units = {
            "years": _YEAR,
            "months": _MONTH,
            "weeks": 7 * 86400,
            "days": 86400,
            "hours": 3600,
            "minutes": 60,
            "seconds": 1,
            "microseconds": 1e-6,
        }
        total = 0.0
        for key, seconds in units.items():
            amount = value.get(key)
            if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                total += amount * seconds
        calendar = bool(value.get("years") or value.get("months"))
        return (total, calendar) if total > 0 else (None, calendar)
    return None, False


def read_schedule(timetable: Any) -> Schedule | str:
    """The schedule in a serialized timetable, or the reason there is none to check.

    Reasons: ``manual``, ``once``, ``continuous``, ``assets`` and ``unsupported``.
    """
    if not isinstance(timetable, dict):
        return "manual" if timetable is None else "unsupported"
    name = str(timetable.get("__type", "")).rsplit(".", 1)[-1]
    if name in NO_SCHEDULE:
        return NO_SCHEDULE[name]
    var = timetable.get("__var")
    if not isinstance(var, dict):
        return "unsupported"
    if isinstance(var.get("timetable"), dict):  # AssetOrTimeSchedule: runs at least on time
        return read_schedule(var["timetable"])
    tz = _tz(var.get("timezone"))
    if isinstance(var.get("expression"), str):
        return Schedule(crons=(var["expression"],), tz=tz)
    crons = var.get("expressions")
    if crons and isinstance(crons, list) and all(isinstance(e, str) for e in crons):
        return Schedule(crons=tuple(crons), tz=tz)
    if "delta" in var:
        seconds, calendar = _delta_seconds(var["delta"])
        if seconds:
            return Schedule(delta_seconds=seconds, calendar=calendar, tz=tz)
    return "unsupported"


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    return None


def fire_times(schedule: Schedule, since: datetime, until: datetime, anchor: datetime | None):
    """Expected run times in ``(since, until]``, newest first, at most MAX_EXPECTED.

    Returns ``(times, complete)``: ``complete`` is False when the cap cut the list short.
    """
    if until <= since:
        return [], True
    if schedule.crons:
        from croniter import croniter  # ships with Airflow; not a dagwick dependency

        found: set[datetime] = set()
        complete = True
        local_until = until.astimezone(schedule.tz)
        for expression in schedule.crons:
            try:
                it = croniter(expression, local_until + timedelta(microseconds=1))
                for _ in range(MAX_EXPECTED + 1):
                    at = it.get_prev(datetime).astimezone(timezone.utc)
                    if at <= since:
                        break
                    found.add(at)
                else:
                    complete = False
            except Exception:  # noqa: S112 - an invalid expression, or one that never fires (Feb 30)
                continue
        times = sorted(found, reverse=True)
        if len(times) > MAX_EXPECTED:
            times, complete = times[:MAX_EXPECTED], False
        return times, complete
    step = schedule.delta_seconds or 0
    if step <= 0:
        return [], True
    base = anchor if anchor is not None else since
    # the newest base + k*step that is <= until
    k = int((until - base).total_seconds() // step)
    times: list[datetime] = []
    while k >= 0:
        at = base + timedelta(seconds=k * step)
        if at <= since:
            break
        if len(times) == MAX_EXPECTED:
            return times, False
        times.append(at)
        k -= 1
    return times, True


def expected_interval(schedule: Schedule, now: datetime) -> float | None:
    """The typical gap between runs in seconds: the delta, or the median cron gap.

    The cron gap is measured up to ``now`` rounded down to the hour, and remembered
    per schedule for that hour: walking a frequent cron back 90 days takes thousands
    of steps, and a fleet has many DAGs on the same few schedules.
    """
    if schedule.delta_seconds:
        return schedule.delta_seconds
    if not schedule.crons:
        return None
    hour = _utc(now).replace(minute=0, second=0, microsecond=0)
    try:
        return _cron_interval(schedule.crons, schedule.tz, hour)
    except TypeError:  # a time zone that can't be a cache key: measure it uncached
        return _cron_interval.__wrapped__(schedule.crons, schedule.tz, hour)


@functools.lru_cache(maxsize=512)
def _cron_interval(crons: tuple[str, ...], tz: tzinfo, now: datetime) -> float | None:
    schedule = Schedule(crons=crons, tz=tz)
    times, _ = fire_times(schedule, now - timedelta(days=WINDOW_DAYS * 3), now, None)
    if len(times) < 2:
        # A rare schedule (say, yearly): look further back for two runs.
        times, _ = fire_times(schedule, now - timedelta(days=800), now, None)
    gaps = [(a - b).total_seconds() for a, b in itertools.pairwise(times)]
    return statistics.median(gaps) if gaps else None


def _checked_since(
    now: datetime, start_date: datetime | None, first_run: datetime | None
) -> datetime:
    """The start of the time the DAG could have run in the window: after its start
    date and its first run."""
    since = now - timedelta(days=WINDOW_DAYS)
    for bound in (_utc(start_date), _utc(first_run)):
        if bound is not None and bound > since:
            since = bound - timedelta(microseconds=1)  # include a run exactly at the bound
    return since


def is_stale(
    interval: float,
    *,
    now: datetime,
    last_success: datetime | None,
    first_run: datetime | None,
    start_date: datetime | None,
    end_date: datetime | None,
) -> bool:
    """Whether the data is stale: the last success is more than STALE_INTERVALS of the
    expected ``interval`` (seconds) old. A DAG that never succeeded is stale once it
    has had that long to do so; a schedule that ended is never stale. The Run
    reliability level and the fleet page use this too (#169, #176)."""
    stale_after = STALE_INTERVALS * interval
    last_success = _utc(last_success)
    if end_date is not None and _utc(end_date) < now - timedelta(seconds=stale_after):
        return False  # the schedule ended; no new data is expected
    if last_success is not None:
        return (now - last_success).total_seconds() > stale_after
    return (now - _checked_since(now, start_date, first_run)).total_seconds() > stale_after


def assess(
    schedule: Schedule | str,
    *,
    now: datetime,
    last_success: datetime | None,
    first_run: datetime | None,
    start_date: datetime | None,
    end_date: datetime | None,
    is_paused: bool,
    count_finished,
) -> dict[str, Any]:
    """Freshness from what is already known; ``count_finished(since, until)`` counts the
    scheduled runs that finished (success or failed) with ``run_after`` in that range."""
    last_success = _utc(last_success)
    result: dict[str, Any] = {
        "scheduled": False,
        "no_schedule_reason": None,
        "expected_interval_seconds": None,
        "last_success": last_success.isoformat() if last_success else None,
        "age_seconds": round((now - last_success).total_seconds(), 1) if last_success else None,
        "stale": False,
        "stale_after_seconds": None,
        "missed_runs": None,
        "missed_since": None,
        "is_paused": bool(is_paused),
    }
    if isinstance(schedule, str):
        result["no_schedule_reason"] = schedule
        return result
    interval = expected_interval(schedule, now)
    if not interval:
        result["no_schedule_reason"] = "unsupported"
        return result
    result["scheduled"] = True
    result["expected_interval_seconds"] = round(interval, 1)
    stale_after = STALE_INTERVALS * interval
    result["stale_after_seconds"] = round(stale_after, 1)

    # Only count time the DAG could have run: after its start and its first run.
    since = _checked_since(now, start_date, first_run)
    # A run gets one interval to finish before it counts as missed.
    until = now - timedelta(seconds=interval)
    if end_date is not None:
        until = min(until, _utc(end_date))

    result["stale"] = is_stale(
        interval,
        now=now,
        last_success=last_success,
        first_run=first_run,
        start_date=start_date,
        end_date=end_date,
    )

    anchor = _utc(start_date) if schedule.delta_seconds and not schedule.calendar else None
    times, complete = fire_times(schedule, since, until, anchor)
    if times:
        checked_from = since if complete else times[-1] - timedelta(microseconds=1)
        finished = count_finished(checked_from, until)
        result["missed_runs"] = max(len(times) - finished, 0)
        result["missed_since"] = (checked_from if complete else times[-1]).isoformat()
    else:
        result["missed_runs"] = 0
    return result


def dag_freshness(dag_id: str, data: dict[str, Any] | None, now: datetime | None = None):
    """Freshness of one DAG; ``data`` is its serialized DAG (``SerializedDagModel.data``)."""
    from airflow.models.dag import DagModel
    from airflow.models.dagrun import DagRun
    from airflow.utils.session import create_session
    from sqlalchemy import func, select

    now = now or datetime.now(timezone.utc)
    dag = (data or {}).get("dag") or {}
    schedule = read_schedule(dag.get("timetable"))
    with create_session() as session:
        is_paused = session.execute(
            select(DagModel.is_paused).where(DagModel.dag_id == dag_id)
        ).scalar()
        last_success = session.execute(
            select(func.max(DagRun.end_date)).where(
                DagRun.dag_id == dag_id, DagRun.state == "success"
            )
        ).scalar()
        first_run = None
        if not isinstance(schedule, str):
            first_run = session.execute(
                select(func.min(DagRun.run_after)).where(DagRun.dag_id == dag_id)
            ).scalar()

        def count_finished(since: datetime, until: datetime) -> int:
            return int(
                session.execute(
                    select(func.count()).where(
                        DagRun.dag_id == dag_id,
                        DagRun.run_type == "scheduled",
                        DagRun.state.in_(("success", "failed")),
                        DagRun.run_after > since,
                        DagRun.run_after <= until,
                    )
                ).scalar()
                or 0
            )

        return assess(
            schedule,
            now=now,
            last_success=last_success,
            first_run=_utc(first_run),
            start_date=_timestamp(dag.get("start_date")),
            end_date=_timestamp(dag.get("end_date")),
            is_paused=bool(is_paused),
            count_finished=count_finished,
        )
