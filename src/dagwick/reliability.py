"""Run reliability (#165): what decides a run's duration, and the time runs lose.

- ``critical_path`` (#170): a long task isn't a problem when it runs beside the slow
  chain. The critical path is the chain of tasks that decided a run's duration; Airflow
  draws a run's bars but never says which ones those are.
- ``time_lost`` (#168): a run that ends green can still lose minutes a day to tasks
  waiting for a pool slot or a worker, and to tries that fail and wait out their
  ``retry_delay``. Airflow shows each try on its own and never adds this up. Only the
  critical path counts: waiting off it doesn't delay the run, and counting it would
  add up parallel branches twice.

Everything here is a pure function over plain records (``Run``, ``Try``, ``Graph``,
``Limits``) with no Airflow or database imports, so each rule is tested with plain
values. Only ``pool_slots`` reads the database (read-only, lazy imports). Not part of
the score.

What Airflow 3 records for each try (checked on real runs of 3.4 and in the 3.1
source; ``tests/test_reliability.py`` has the cases):

- ``scheduled_dttm``: the try was ready to run (upstream done, or its ``retry_delay``
  over). ``queued_dttm``: the scheduler handed it to the executor. ``start_date``: a
  worker started it.
- The scheduler checks pools, ``max_active_tasks`` and ``max_active_tis_per_dag`` /
  ``max_active_tis_per_dagrun`` *before* it queues a try. So waiting on those is
  ``queued - scheduled`` (``scheduling``), and ``start - queued`` (``queue``) is
  waiting for a worker to pick the try up. ``max_active_tasks`` counts per run.
- A try that defers keeps its first ``start_date``. When its trigger fires,
  ``scheduled_dttm`` and ``queued_dttm`` are set again, after the start.
- A sensor in reschedule mode keeps one try whose row holds only its last poke. The
  earlier pokes are rows of ``task_reschedule``.
- Every try has its own row: ``task_instance_history`` holds the earlier tries on
  3.1-3.3, archived rows of ``task_instance`` on 3.4. A manual clear also starts a
  new try. It raises ``max_tries``, and clearing a finished run resets the run's
  ``start_date``.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import cached_property
from itertools import accumulate, pairwise
from typing import Any

from dagwick.settings import DEFAULT_RELIABILITY

log = logging.getLogger(__name__)

TOP_TASKS = 3  # tasks named under the time lost, most first
# "Waits longer than it runs": the median wait beats the median run time, and is at
# least this long. Below half a minute, waiting is noise next to a short task.
WAITS_LONGER_MIN_SECONDS = 30.0
# With queue times on fewer than this share of tries (some runs, e.g. dag.test(), skip
# the scheduler's queue), the waiting would be a guess: report retries only.
MIN_QUEUE_TIME_SHARE = 0.5
# Workers and the scheduler have their own clocks. A try queued up to this long after
# its start is clock skew, not a try that deferred and came back.
SKEW_SECONDS = 1.0
# A cause is named for at least this much waiting: below it, the scheduler loop's own
# latency (milliseconds a try) would get a cause it doesn't deserve.
MIN_HINT_SECONDS = 1.0
DEFAULT_POOL = "default_pool"  # every task's pool unless it sets one, so never blamed alone
RAN = frozenset({"success", "failed", "up_for_retry"})  # skipped and upstream_failed never ran

Key = tuple[str, str, int]  # run_id, task_id, map_index: one task instance


@dataclass(frozen=True)
class Run:
    """A finished DAG run: a row of ``dag_run`` (``fetch_reliability``, #167).

    Every timestamp and the version may be None: not recorded, so unknown (never 0).
    """

    run_id: str
    state: str
    start: datetime | None = None
    end: datetime | None = None
    version: str | None = None  # the DAG version it ran, to pick its task graph
    run_type: str | None = None  # scheduled, manual, backfill, asset_triggered
    queued: datetime | None = None  # queued_at
    run_after: datetime | None = None  # when it was due (run_after, else logical_date)
    # Its task instances that finished (success or failed) and, of those, the ones
    # that took more than one try. Counted in SQL for every run in the window.
    tasks_finished: int | None = None
    tasks_retried: int | None = None


@dataclass(frozen=True)
class Try:
    """One try of one task instance: a row of ``task_instance`` or of its history.

    Read for the last DETAIL_RUNS runs only. ``map_index`` is -1 for a task that isn't
    mapped; sections group a mapped task's instances as they need (usually by task_id).
    """

    run_id: str
    task_id: str
    try_number: int
    state: str | None
    start: datetime | None = None
    end: datetime | None = None
    queued: datetime | None = None
    scheduled: datetime | None = None
    map_index: int = -1
    max_tries: int | None = None
    pool: str | None = None
    pool_slots: int = 1
    rescheduled: bool = False  # it has rows in task_reschedule: a sensor in reschedule mode
    # The earliest start_date of those rows: its row's start_date is only its last poke.
    first_poke: datetime | None = None
    operator: str | None = None

    @cached_property
    def seconds(self) -> tuple[float | None, float | None, float | None, float | None]:
        """scheduled, queued, start and end as seconds since the epoch (None when not
        recorded), worked out once: a DAG's tries are read many times."""
        return (_ts(self.scheduled), _ts(self.queued), _ts(self.start), _ts(self.end))


@dataclass(frozen=True)
class Limits:
    """The concurrency limits a serialized DAG sets (see ``concurrency_limits``)."""

    max_active_tasks: int | None = None
    max_active_tis_per_dag: Mapping[str, int] = field(default_factory=dict)  # by task_id
    max_active_tis_per_dagrun: Mapping[str, int] = field(default_factory=dict)  # by task_id


@dataclass(frozen=True)
class Wait:
    """How long one try waited before it started, in seconds."""

    scheduling: float | None  # scheduled -> queued: pools, concurrency limits, executor slots
    queue: float  # queued -> start: a worker picking the try up

    @property
    def total(self) -> float:
        return (self.scheduling or 0.0) + self.queue


@dataclass(frozen=True)
class Loss:
    """Time lost before the final try started, in seconds: one task instance, or a sum."""

    scheduling: float = 0.0
    queue: float = 0.0
    retries: float = 0.0

    @property
    def total(self) -> float:
        return self.scheduling + self.queue + self.retries

    def __add__(self, other: Loss) -> Loss:
        return Loss(
            self.scheduling + other.scheduling,
            self.queue + other.queue,
            self.retries + other.retries,
        )


def _ts(value: datetime | None) -> float | None:
    """Seconds since the epoch; naive datetimes (SQLite) are UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def _state(value: Any) -> str | None:
    return None if value is None else str(getattr(value, "value", value))


def _fired(t: Try) -> float | None:
    """When a deferred try's trigger fired: the first time it was scheduled or queued
    again after its start. None when it didn't defer."""
    scheduled, queued, start, _ = t.seconds
    if start is None:
        return None
    later = [x for x in (scheduled, queued) if x is not None and x - start > SKEW_SECONDS]
    return min(later) if later else None


def deferred(t: Try) -> bool:
    """Whether the try deferred: it was scheduled or queued again after it started."""
    return _fired(t) is not None


def waiting(t: Try) -> Wait | None:
    """How long the try waited before a worker started it; None when that is unknown.

    Unknown when Airflow didn't record when it was queued, when it deferred (its wait
    before the first start was overwritten, and the time on its trigger isn't
    waiting), and for a sensor in reschedule mode (its row holds only the last poke).
    ``scheduling`` is None when only ``scheduled_dttm`` is missing.
    """
    if t.rescheduled or deferred(t):
        return None
    scheduled, queued, start, _ = t.seconds
    if start is None or queued is None:
        return None
    return Wait(
        scheduling=None if scheduled is None else max(queued - scheduled, 0.0),
        queue=max(start - queued, 0.0),
    )


def _on_worker(t: Try) -> bool:
    """False for a try the scheduler finished itself (an EmptyOperator): never queued."""
    return not (t.queued is None and t.scheduled is None and t.start == t.end)


def _last_clear(ordered: Sequence[Try]) -> int:
    """Index of the first try after the last manual clear. A clear raises max_tries;
    automatic retries keep it. And Airflow never retries a try that succeeded, so a
    try after a success was cleared too (docs/retry-outcomes.md has what each version
    records)."""
    for i in range(len(ordered) - 1, 0, -1):
        before, after = ordered[i - 1].max_tries, ordered[i].max_tries
        if before is not None and after is not None and before != after:
            return i
        if _state(ordered[i - 1].state) == "success":
            return i
    return 0


def chains(tries: Iterable[Try], runs: Iterable[Run]) -> dict[Key, list[Try]]:
    """Each task instance's tries that count, oldest first.

    A try counts when it is from one of ``runs``, ran (it has a start and didn't end
    skipped or upstream_failed), and came after the last manual clear: a clear starts a
    new try but isn't a retry, and the time before it isn't part of the run. One try
    per try number; a duplicate (a try read from both tables) keeps the finished copy.
    """
    starts = {r.run_id: _ts(r.start) for r in runs}
    found: dict[Key, dict[int, Try]] = defaultdict(dict)
    for t in tries:
        start = t.seconds[2]
        if t.run_id not in starts or start is None or _state(t.state) not in RAN:
            continue
        run_start = starts[t.run_id]
        if run_start is not None and start < run_start - SKEW_SECONDS:
            continue  # it ran before the run was cleared and started again
        same = found[(t.run_id, t.task_id, t.map_index)]
        seen = same.get(t.try_number)
        if seen is None or (seen.end is None and t.end is not None):
            same[t.try_number] = t
    result = {}
    for key, by_number in found.items():
        if len(by_number) == 1:  # most task instances: one try
            result[key] = list(by_number.values())
            continue
        ordered = [by_number[n] for n in sorted(by_number)]
        result[key] = ordered[_last_clear(ordered) :]
    return result


def retry_overhead(chain: Sequence[Try]) -> float:
    """What retrying cost one task instance: the failed tries' run time and the
    ``retry_delay`` between tries, in seconds.

    The final try's start minus the first try's, less two things. The later tries'
    waiting is counted by ``waiting``, so it isn't counted twice. And a deferred try's
    time from its start until its trigger fired is not lost time. ``chain`` is one
    task instance's tries, as ``chains`` returns them.
    """
    if len(chain) < 2:
        return 0.0
    first, final = chain[0].seconds[2], chain[-1].seconds[2]
    if first is None or final is None:
        return 0.0
    lost = final - first
    for t in chain[1:]:
        wait = waiting(t)
        if wait is not None:
            lost -= wait.total
    for t in chain[:-1]:
        fired, start = _fired(t), t.seconds[2]
        if fired is not None and start is not None:
            lost -= fired - start
    return max(lost, 0.0)


def instance_loss(chain: Sequence[Try], count_waiting: bool = True) -> Loss:
    """Time one task instance lost before its final try started: its tries' waiting
    and its retry overhead. When every timestamp is known, that is the final try's
    start minus the first try's ``scheduled_dttm``, less any time spent deferred."""
    waits = [w for w in map(waiting, chain) if w is not None] if count_waiting else []
    return Loss(
        scheduling=sum(w.scheduling or 0.0 for w in waits),
        queue=sum(w.queue for w in waits),
        retries=retry_overhead(chain),
    )


def _finish(chain: Sequence[Try]) -> tuple[float, float]:
    _, _, start, end = chain[-1].seconds
    start = 0.0 if start is None else start
    return (start if end is None else end, 0.0 if end is None else end - start)


def held_up(instances: Iterable[Sequence[Try]]) -> Sequence[Try]:
    """Of one task's instances in a run, the one that finished last (ties: the longer
    final try). A mapped task's instances run side by side, so that is the one that
    held the run up, and only its waiting and retries delayed it."""
    return max(instances, key=_finish)


def _on_path(
    run_chains: Mapping[Key, Sequence[Try]], path: Collection[str]
) -> dict[str, Sequence[Try]]:
    """task_id -> the instance that held the run up, for the tasks on its path. A sensor
    in reschedule mode is left out: the gaps between its pokes are by design."""
    by_task: dict[str, list[Sequence[Try]]] = defaultdict(list)
    for (_, task_id, _), chain in run_chains.items():
        if task_id in path:
            by_task[task_id].append(chain)
    picked = {task_id: held_up(instances) for task_id, instances in by_task.items()}
    return {
        task_id: chain for task_id, chain in picked.items() if not any(t.rescheduled for t in chain)
    }


def run_time_lost(
    run_chains: Mapping[Key, Sequence[Try]], path: Collection[str], count_waiting: bool = True
) -> dict[str, Loss]:
    """Time lost per task on one run's critical path: what delayed that run.

    ``run_chains`` are one run's task instances (from ``chains``) and ``path`` the
    task ids on its critical path (#170).
    """
    return {
        task_id: instance_loss(chain, count_waiting)
        for task_id, chain in _on_path(run_chains, path).items()
    }


class _Load:
    """How much a group of tries held at a moment, each from when it was queued (or
    started) to its end: task instances, or with ``slots`` the pool slots they took.

    Sorted starts and ends with running sums, so each question is two bisects.
    """

    def __init__(self, tries: Iterable[Try], slots: bool = False) -> None:
        spans = []
        for t in tries:
            _, queued, start, end = t.seconds
            begin = start if queued is None else queued
            if begin is not None and end is not None and begin < end:
                spans.append((begin, end, max(t.pool_slots, 1) if slots else 1))
        starts = sorted((b, w) for b, _, w in spans)
        ends = sorted((e, w) for _, e, w in spans)
        self._starts = [b for b, _ in starts]
        self._ends = [e for e, _ in ends]
        self._start_sums = [0, *accumulate(w for _, w in starts)]
        self._end_sums = [0, *accumulate(w for _, w in ends)]

    def at(self, moment: float) -> int:
        return (
            self._start_sums[bisect_right(self._starts, moment)]
            - self._end_sums[bisect_right(self._ends, moment)]
        )


class _Causes:
    """Why tries waited, from the tries already read: no guessing beyond them."""

    def __init__(self, tries: Iterable[Try], limits: Limits, pools: Mapping[str, int]) -> None:
        self.limits, self.pools = limits, pools
        self._groups: dict[tuple[str, Any], list[Try]] = defaultdict(list)
        for t in tries:
            if t.pool:
                self._groups[("pool", t.pool)].append(t)
            self._groups[("run", t.run_id)].append(t)
            self._groups[("task", t.task_id)].append(t)
        self._loads: dict[tuple[str, Any], _Load] = {}

    def _load(self, group: str, key: Any) -> _Load:
        """The load of one pool, run, task, or task in a run, worked out when first asked.
        Pools count slots; concurrency limits count task instances, whatever their slots."""
        found = self._loads.get((group, key))
        if found is None:
            if group == "run_task":
                run_id, task_id = key
                tries = [t for t in self._groups.get(("run", run_id), ()) if t.task_id == task_id]
            else:
                tries = self._groups.get((group, key), [])
            found = self._loads[(group, key)] = _Load(tries, slots=group == "pool")
        return found

    def of(self, t: Try, wait: Wait) -> tuple[Any, ...]:
        """What held a try in the scheduled state, checked halfway through its wait.

        First what this DAG's own tries show: they filled its pool, or reached a
        concurrency limit. Then its pool if it isn't the default one, as other DAGs'
        tries that may fill it aren't read. Otherwise it waited for a worker slot.
        """
        scheduled = t.seconds[0]
        if scheduled is None or not wait.scheduling:
            return ("worker",)
        moment = scheduled + wait.scheduling / 2
        slots = self.pools.get(t.pool or "")
        if (
            t.pool
            and slots is not None
            and slots >= 0
            and self._load("pool", t.pool).at(moment) + max(t.pool_slots, 1) > slots
        ):
            return ("pool", t.pool, slots)
        limits = self.limits
        for name, limit, group, key in (
            (
                "max_active_tis_per_dagrun",
                limits.max_active_tis_per_dagrun.get(t.task_id),
                "run_task",
                (t.run_id, t.task_id),
            ),
            (
                "max_active_tis_per_dag",
                limits.max_active_tis_per_dag.get(t.task_id),
                "task",
                t.task_id,
            ),
            ("max_active_tasks", limits.max_active_tasks, "run", t.run_id),
        ):
            if limit and self._load(group, key).at(moment) >= limit:
                return ("limit", name, limit)
        if t.pool and t.pool != DEFAULT_POOL and (slots is None or slots >= 0):
            return ("pool", t.pool, slots)  # a pool other DAGs share can be full of theirs
        return ("worker",)

    def hint(self, counted: Iterable[tuple[Try, Wait]]) -> dict[str, Any] | None:
        """The cause behind the most waiting, as ``{kind, text, share_pct, ...}``."""
        seconds: Counter[tuple[Any, ...]] = Counter()
        for t, wait in counted:
            if wait.scheduling is not None:
                seconds[self.of(t, wait)] += wait.scheduling
            seconds[("worker",)] += wait.queue
        total = sum(seconds.values())
        if total < MIN_HINT_SECONDS:
            return None
        cause, spent = max(seconds.items(), key=lambda item: item[1])
        share = round(spent / total * 100, 1)
        if cause[0] == "pool":
            _, pool, slots = cause
            room = f" ({slots} slot{'' if slots == 1 else 's'})" if slots is not None else ""
            return {
                "kind": "pool",
                "pool": pool,
                "slots": slots,
                "text": f"waited in pool `{pool}`{room}",
                "share_pct": share,
            }
        if cause[0] == "limit":
            _, name, limit = cause
            return {
                "kind": "limit",
                "limit": name,
                "value": limit,
                "text": f"limited by `{name}={limit}`",
                "share_pct": share,
            }
        return {"kind": "worker", "text": "waiting for a worker", "share_pct": share}


def waits_longer_than_runs(all_chains: Mapping[Key, Sequence[Try]]) -> list[dict[str, Any]]:
    """Tasks whose median wait is longer than their median run time, and at least
    WAITS_LONGER_MIN_SECONDS. Every try with a known wait counts, on the critical path
    or not; longest wait first."""
    waits: dict[str, list[float]] = defaultdict(list)
    runs: dict[str, list[float]] = defaultdict(list)
    for (_, task_id, _), chain in all_chains.items():
        for t in chain:
            wait, (_, _, start, end) = waiting(t), t.seconds
            if wait is not None and start is not None and end is not None:
                waits[task_id].append(wait.total)
                runs[task_id].append(max(end - start, 0.0))
    flagged = []
    for task_id, task_waits in waits.items():
        wait, run = statistics.median(task_waits), statistics.median(runs[task_id])
        if wait > run and wait >= WAITS_LONGER_MIN_SECONDS:
            flagged.append(
                {
                    "task_id": task_id,
                    "median_wait_seconds": round(wait, 1),
                    "median_run_seconds": round(run, 1),
                    "tries": len(task_waits),
                }
            )
    return sorted(flagged, key=lambda f: (-f["median_wait_seconds"], f["task_id"]))


def _rescheduled_sensors(all_chains: Mapping[Key, Sequence[Try]]) -> list[dict[str, Any]]:
    runs: dict[str, set[str]] = defaultdict(set)
    for (run_id, task_id, _), chain in all_chains.items():
        if any(t.rescheduled for t in chain):
            runs[task_id].add(run_id)
    return [{"task_id": task_id, "runs": len(runs[task_id])} for task_id in sorted(runs)]


def _by_run(all_chains: Mapping[Key, list[Try]]) -> dict[str, dict[Key, list[Try]]]:
    by_run: dict[str, dict[Key, list[Try]]] = defaultdict(dict)
    for key, chain in all_chains.items():
        by_run[key[0]][key] = chain
    return by_run


def _empty(reason: str, measured: int, window_runs: int) -> dict[str, Any]:
    return {
        "seconds": None,
        "estimated": False,
        "runs": measured,
        "window_runs": window_runs,
        "share_pct": None,
        "breakdown": None,
        "top_tasks": [],
        "cause": None,
        "waits_longer_than_runs": [],
        "rescheduled_sensors": [],
        "left_out": {"deferred": 0, "no_queue_time": 0},
        "reason": reason,
    }


def time_lost(
    runs: Sequence[Run],
    tries: Iterable[Try],
    paths: Mapping[str, Collection[str]],
    window_runs: int | None = None,
    limits: Limits | None = None,
    pools: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """The Run reliability section "time lost to retries and waiting" (#168).

    ``runs`` are the runs with per-try detail (the last DETAIL_RUNS, #167) and
    ``tries`` their tries. ``paths`` maps each run_id to the task ids on its critical
    path (#170); runs without one are left out. ``window_runs`` counts every finished
    run in the window: when it is larger, the total is scaled up to it and
    ``estimated`` is true. ``limits`` come from the serialized DAG
    (``concurrency_limits``) and ``pools`` from ``pool_slots``; both only feed the
    cause hints.

    Seconds are summed over the measured runs (scaled when estimated). The parts of
    ``breakdown`` add up to ``seconds``. ``reason`` is None, or "no_runs",
    "no_critical_path", or "no_queue_times" (most tries have no queue time, so only
    retries are counted and ``queue`` and ``scheduling`` are None).
    """
    runs = list(runs)
    window = max(window_runs or 0, len(runs))
    if not runs:
        return _empty("no_runs", 0, window)
    all_tries = list(tries)
    all_chains = chains(all_tries, runs)
    measured = [r for r in runs if paths.get(r.run_id)]
    if not measured:
        return _empty("no_critical_path", 0, window)

    on_worker = [t for chain in all_chains.values() for t in chain if _on_worker(t)]
    queued = sum(1 for t in on_worker if t.queued is not None)
    no_queue_times = bool(on_worker) and queued < MIN_QUEUE_TIME_SHARE * len(on_worker)

    by_run = _by_run(all_chains)
    total = Loss()
    per_task: dict[str, Loss] = defaultdict(Loss)
    task_runs: Counter[str] = Counter()
    counted: dict[str, list[tuple[Try, Wait]]] = defaultdict(list)
    left_out: Counter[str] = Counter()
    for run in measured:
        held = _on_path(by_run.get(run.run_id, {}), set(paths[run.run_id]))
        for task_id, chain in held.items():
            loss = instance_loss(chain, count_waiting=not no_queue_times)
            total += loss
            per_task[task_id] += loss
            if round(loss.total, 1) > 0:
                task_runs[task_id] += 1
            for t in chain:
                wait = waiting(t)
                if wait is not None:
                    counted[task_id].append((t, wait))
                elif deferred(t):
                    left_out["deferred"] += 1
                elif _on_worker(t):
                    left_out["no_queue_time"] += 1

    factor = window / len(measured)
    durations = [_ts(r.end) - _ts(r.start) for r in measured if r.start and r.end]
    run_time = sum(d for d in durations if d > 0)
    causes = None if no_queue_times else _Causes(all_tries, limits or Limits(), pools or {})

    def scaled(seconds: float) -> float:
        return round(seconds * factor, 1)

    def parts(loss: Loss) -> dict[str, float | None]:
        return {
            "retries": scaled(loss.retries),
            "queue": None if no_queue_times else scaled(loss.queue),
            "scheduling": None if no_queue_times else scaled(loss.scheduling),
        }

    ranked = sorted(
        (item for item in per_task.items() if scaled(item[1].total) > 0),
        key=lambda item: (-item[1].total, item[0]),
    )
    return {
        "seconds": scaled(total.total),
        "estimated": factor > 1,
        "runs": len(measured),
        "window_runs": window,
        "share_pct": round(total.total / run_time * 100, 1) if run_time > 0 else None,
        "breakdown": parts(total),
        "top_tasks": [
            {
                "task_id": task_id,
                "seconds": scaled(loss.total),
                **parts(loss),
                "runs": task_runs[task_id],
                "cause": causes.hint(counted[task_id]) if causes else None,
            }
            for task_id, loss in ranked[:TOP_TASKS]
        ],
        "cause": causes.hint(c for cs in counted.values() for c in cs) if causes else None,
        "waits_longer_than_runs": [] if no_queue_times else waits_longer_than_runs(all_chains),
        "rescheduled_sensors": _rescheduled_sensors(all_chains),
        "left_out": {"deferred": left_out["deferred"], "no_queue_time": left_out["no_queue_time"]},
        "reason": "no_queue_times" if no_queue_times else None,
    }


# --- The critical path of a typical run (#170) ---------------------------------------

RECENT_DAYS = 7  # the typical run comes from the last week, when a run succeeded in it
# A task on the critical path in at least this share of runs is drawn as critical, even
# when the run shown took another path.
CRITICAL_SHARE_PCT = 50.0


@dataclass(frozen=True)
class Graph:
    """A DAG's task dependencies, from its serialized form (see ``task_graph``)."""

    upstream: Mapping[str, frozenset[str]] = field(default_factory=dict)  # by task_id
    groups: Mapping[str, str] = field(default_factory=dict)  # task_id -> its task group
    setup: frozenset[str] = frozenset()
    teardown: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Node:
    """One task in one run, all its instances (map indexes) as one bar."""

    task_id: str
    instances: tuple[Sequence[Try], ...]
    start: float  # the first start of any instance (a sensor's first poke)
    end: float  # the last end of any instance

    @property
    def duration(self) -> float:
        return self.end - self.start


def _first_start(chain: Sequence[Try]) -> float:
    start = chain[0].seconds[2] or 0.0  # chains() keeps only tries that started
    poke = _ts(chain[0].first_poke)
    return start if poke is None else min(poke, start)


def _nodes(run_chains: Mapping[Key, Sequence[Try]]) -> dict[str, _Node]:
    by_task: dict[str, list[Sequence[Try]]] = defaultdict(list)
    for (_, task_id, _), chain in run_chains.items():
        by_task[task_id].append(chain)
    return {
        task_id: _Node(
            task_id,
            tuple(instances),
            min(_first_start(c) for c in instances),
            max(_finish(c)[0] for c in instances),
        )
        for task_id, instances in by_task.items()
    }


def _held_by(node: _Node, nodes: Mapping[str, _Node], graph: Graph) -> list[_Node]:
    """The upstream tasks that ran and had ended when this one started: the ones that
    could have held it up."""
    return [
        nodes[u]
        for u in graph.upstream.get(node.task_id, ())
        if u in nodes and nodes[u].end <= node.start + SKEW_SECONDS
    ]


def _rank(node: _Node) -> tuple[float, float, str]:
    return (node.end, node.duration, node.task_id)  # the last to end; ties: the longer


def path_of(run_chains: Mapping[Key, Sequence[Try]], graph: Graph) -> list[str]:
    """One run's critical path, first task first: the tasks that decided its run time.

    Walk back from the task that finished last: at each step, to the upstream task
    that finished last (it held this one up), until a task that nothing held up. Ties
    go to the longer-running task. A mapped task is one node, from its first start to
    its last end. ``run_chains`` are one run's task instances, from ``chains``.
    """
    nodes = _nodes(run_chains)
    if not nodes:
        return []
    node = max(nodes.values(), key=_rank)
    path = [node.task_id]
    while held := [n for n in _held_by(node, nodes, graph) if n.task_id not in path]:
        node = max(held, key=_rank)
        path.append(node.task_id)
    return path[::-1]


def _graph_for(run: Run, graph: Graph, graphs: Mapping[str, Graph] | None) -> Graph:
    """The graph of the DAG version the run used when it is known, else the latest."""
    if graphs and run.version is not None and run.version in graphs:
        return graphs[run.version]
    return graph


def run_paths(
    runs: Sequence[Run],
    tries: Iterable[Try],
    graph: Graph,
    graphs: Mapping[str, Graph] | None = None,
) -> dict[str, list[str]]:
    """run_id -> its critical path (``path_of``), for every run with tries: the
    ``paths`` that ``time_lost`` counts. ``graphs`` maps DAG versions to their graphs;
    a run of a version not in it uses ``graph``, the latest."""
    by_run = _by_run(chains(tries, runs))
    return {
        r.run_id: path_of(by_run[r.run_id], _graph_for(r, graph, graphs))
        for r in runs
        if by_run.get(r.run_id)
    }


def representative_run(runs: Iterable[Run], now: datetime) -> tuple[Run | None, bool]:
    """The run that stands for a typical run, and whether it is a fallback.

    The successful run of the last RECENT_DAYS whose duration is closest to their
    median; the newest on a tie. A real run, so every bar links to a real task
    instance. When no run succeeded that recently, the same over all ``runs``, and the
    second value is True.
    """
    ok = [r for r in runs if _state(r.state) == "success" and r.start and r.end]
    since = (_ts(now) or 0.0) - RECENT_DAYS * 86400
    recent = [r for r in ok if (_ts(r.end) or 0.0) >= since]
    pool = recent or ok
    if not pool:
        return None, False
    took = {r.run_id: (_ts(r.end) or 0.0) - (_ts(r.start) or 0.0) for r in pool}
    middle = statistics.median(took.values())
    best = min(pool, key=lambda r: (abs(took[r.run_id] - middle), -(_ts(r.end) or 0.0)))
    return best, not recent


def _slack(nodes: Mapping[str, _Node], graph: Graph) -> dict[str, float]:
    """How much later each task could have finished without delaying the run: its
    latest finish minus its actual finish. Zero on the critical path.

    The latest finish works back from the run's last end, through the tasks each task
    could have held up, keeping how long each of those took from the moment it could
    start (its own run time, waiting and retries).
    """
    last = max(n.end for n in nodes.values())
    held = {t: _held_by(n, nodes, graph) for t, n in nodes.items()}
    holds: dict[str, list[str]] = defaultdict(list)
    for t, ups in held.items():
        for u in ups:
            holds[u.task_id].append(t)
    ready = {t: max((u.end for u in ups), default=nodes[t].start) for t, ups in held.items()}
    latest: dict[str, float] = {}
    pending = {t: len(holds[t]) for t in nodes}
    todo = [t for t, n in pending.items() if n == 0]
    while todo:  # each task after every task it could have held up
        t = todo.pop()
        latest[t] = min(
            (latest[d] - (nodes[d].end - ready[d]) for d in holds[t]),
            default=last,
        )
        for u in held[t]:
            pending[u.task_id] -= 1
            if pending[u.task_id] == 0:
                todo.append(u.task_id)
    return {t: max(at - nodes[t].end, 0.0) for t, at in latest.items()}


def _merged(spans: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Overlapping spans as one: a mapped task's instances fail and wait side by side."""
    merged: list[tuple[float, float]] = []
    for start, end in sorted(s for s in spans if s[0] < s[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _takeaway(
    nodes: Mapping[str, _Node], path: Sequence[str], took: float, pct: Mapping[str, float]
) -> dict[str, Any]:
    """One sentence about the longest task: would making it faster make runs faster?

    On this run's path, it is that much of the run. Never on the path, it saves
    nothing. On the path in only some runs (``pct``: % of runs), it saves time only in
    those, so the sentence says how many.
    """
    longest = max(nodes.values(), key=lambda n: (n.duration, n.task_id))
    task_id = longest.task_id
    share = round(longest.duration / took * 100) if took > 0 else 100
    if task_id in path:
        kind, text = "longest_on_path", f"is {share} % of the run and on the critical path."
    elif not pct.get(task_id):
        kind = "longest_off_path"
        text = "is the longest task but off the critical path: optimising it saves 0 s."
    else:
        kind = "longest_sometimes_on_path"
        text = f"is the longest task, on the critical path in {pct[task_id]:g} % of runs."
    return {"kind": kind, "task_id": task_id, "share_pct": share, "text": f"`{task_id}` {text}"}


def _no_path(reason: str) -> dict[str, Any]:
    return {
        "run_id": None,
        "start": None,
        "duration_seconds": None,
        "version": None,
        "fallback": False,
        "runs": 0,
        "path": [],
        "tasks": [],
        "takeaway": None,
        "reason": reason,
    }


def critical_path(
    runs: Sequence[Run],
    tries: Iterable[Try],
    graph: Graph,
    now: datetime,
    graphs: Mapping[str, Graph] | None = None,
) -> dict[str, Any]:
    """The Run reliability section "critical path of a typical run" (#170).

    One real run (``representative_run``) as rows for a Gantt chart, each task marked
    on or off its critical path. Across the successful ``runs``, the share of runs
    each task was on the path in; a task on it in CRITICAL_SHARE_PCT of them is
    ``critical`` even when this run took another path. Off the path, ``slack`` is how
    much longer a task could have run before it delayed the run. ``graph`` is the DAG's
    latest task graph and ``graphs`` the graphs of older DAG versions, by version.

    Times are seconds after the run's start. ``reason`` is None, or
    "no_successful_runs" when no run with tries succeeded.
    """
    runs = list(runs)
    by_run = _by_run(chains(tries, runs))
    run, fallback = representative_run([r for r in runs if by_run.get(r.run_id)], now)
    if run is None:
        return _no_path("no_successful_runs")
    run_graph = _graph_for(run, graph, graphs)
    nodes = _nodes(by_run[run.run_id])
    path = path_of(by_run[run.run_id], run_graph)

    ran: Counter[str] = Counter()
    on_path: Counter[str] = Counter()
    typical = [r for r in runs if _state(r.state) == "success" and by_run.get(r.run_id)]
    for r in typical:
        ran.update({task_id for (_, task_id, _) in by_run[r.run_id]})
        same = r.run_id == run.run_id
        on_path.update(path if same else path_of(by_run[r.run_id], _graph_for(r, graph, graphs)))
    pct = {t: round(on_path[t] / ran[t] * 100, 1) for t in nodes}  # the run is in `typical`
    slack = _slack(nodes, run_graph)
    origin = _ts(run.start) or 0.0
    took = (_ts(run.end) or origin) - origin

    def at(seconds: float) -> float:
        return round(seconds - origin, 1)

    def row(node: _Node) -> dict[str, Any]:
        instances = node.instances
        last = held_up(instances)[-1]
        wait = waiting(min(instances, key=_first_start)[0])
        failed = _merged(
            (t.seconds[2] or 0.0, t.seconds[3] or 0.0) for c in instances for t in c[:-1]
        )
        between = _merged(  # retry_delay, then waiting to start again
            (done.seconds[3] or 0.0, again.seconds[2] or 0.0)
            for c in instances
            for done, again in pairwise(c)
        )
        gaps = _merged(
            [(t.seconds[2] or 0.0, _fired(t) or 0.0) for c in instances for t in c if deferred(t)]
            + [
                (_ts(t.first_poke) or 0.0, t.seconds[2] or 0.0)
                for c in instances
                for t in c
                if t.first_poke is not None
            ]
        )
        on = node.task_id in path
        known_slack = slack.get(node.task_id)
        return {
            "task_id": node.task_id,
            "group": run_graph.groups.get(node.task_id),
            "start": at(node.start),
            "end": at(node.end),
            "waiting": None if wait is None else round(wait.total, 1),
            "failed": [[at(s), at(e)] for s, e in failed],
            "between_tries": [[at(s), at(e)] for s, e in between],
            "gaps": [[at(s), at(e)] for s, e in gaps],
            "tries": max(len(c) for c in instances),
            "mapped": len(instances) if any(c[0].map_index >= 0 for c in instances) else None,
            "map_index": last.map_index,
            "try_number": last.try_number,
            "state": _state(last.state),
            "on_path": on,
            "critical": on or pct[node.task_id] >= CRITICAL_SHARE_PCT,
            "on_path_pct": pct[node.task_id],
            "slack": None if on or known_slack is None else round(known_slack, 1),
            "setup": node.task_id in run_graph.setup,
            "teardown": node.task_id in run_graph.teardown,
        }

    return {
        "run_id": run.run_id,
        "start": datetime.fromtimestamp(origin, timezone.utc).isoformat(),
        "duration_seconds": round(took, 1),
        "version": run.version,
        "fallback": fallback,
        "runs": len(typical),
        "path": path,
        "tasks": [row(n) for n in sorted(nodes.values(), key=lambda n: (n.start, n.task_id))],
        "takeaway": _takeaway(nodes, path, took, pct),
        "reason": None,
    }


def task_graph(data: Any) -> Graph:
    """The task dependencies of a serialized DAG: the plain dict the api-server
    stores, so no DAG code runs. Each task's upstream tasks, its task group, and which
    tasks are setup or teardown tasks."""
    try:
        dag = data["dag"]
        tasks = dag.get("tasks") or []
    except (KeyError, TypeError, AttributeError):
        return Graph()
    upstream: dict[str, set[str]] = defaultdict(set)
    setup, teardown = set(), set()
    for task in tasks:
        body = task.get("__var", task) if isinstance(task, dict) else None
        if not isinstance(body, dict) or not isinstance(body.get("task_id"), str):
            continue
        task_id = body["task_id"]
        upstream.setdefault(task_id, set())  # a task with no upstream is still a task
        downstream = body.get("downstream_task_ids")
        for down in downstream if isinstance(downstream, list) else []:
            if isinstance(down, str):
                upstream[down].add(task_id)
        if body.get("is_setup") is True or body.get("_is_setup") is True:
            setup.add(task_id)
        if body.get("is_teardown") is True or body.get("_is_teardown") is True:
            teardown.add(task_id)
    groups: dict[str, str] = {}
    todo: list[tuple[Any, str | None]] = [(dag.get("task_group"), None)]
    while todo:
        group, group_id = todo.pop()
        if not isinstance(group, dict):
            continue
        children = group.get("children")
        for child in children.values() if isinstance(children, dict) else []:
            if not isinstance(child, list | tuple) or len(child) != 2:
                continue
            kind, value = child
            if kind == "taskgroup" and isinstance(value, dict):
                name = value.get("_group_id")
                if not isinstance(name, str) or not name:
                    continue
                # Stored by its own name; its id is prefixed like Airflow's TaskGroup.group_id.
                prefixed = group_id and group.get("prefix_group_id", True) is not False
                todo.append((value, f"{group_id}.{name}" if prefixed else name))
            elif kind == "operator" and isinstance(value, str) and group_id:
                groups[value] = group_id
    return Graph(
        {t: frozenset(u) for t, u in upstream.items()},
        groups,
        frozenset(setup),
        frozenset(teardown),
    )


def _positive(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def concurrency_limits(data: Any) -> Limits:
    """The limits a serialized DAG sets: the plain dict the api-server stores, so no DAG
    code runs. A mapped task keeps its limits in ``partial_kwargs``."""
    try:
        dag = data["dag"]
        tasks = dag.get("tasks") or []
    except (KeyError, TypeError, AttributeError):
        return Limits()
    per_dag: dict[str, int] = {}
    per_run: dict[str, int] = {}
    for task in tasks:
        body = task.get("__var", task) if isinstance(task, dict) else None
        if not isinstance(body, dict) or not isinstance(body.get("task_id"), str):
            continue
        partial = body.get("partial_kwargs")
        partial = partial if isinstance(partial, dict) else {}
        for name, found in (
            ("max_active_tis_per_dag", per_dag),
            ("max_active_tis_per_dagrun", per_run),
        ):
            limit = _positive(body.get(name, partial.get(name)))
            if limit:
                found[body["task_id"]] = limit
    return Limits(_positive(dag.get("max_active_tasks")), per_dag, per_run)


def pool_slots(names: Iterable[str]) -> dict[str, int]:
    """pool -> slots for the named pools that exist (-1 is unlimited). Read-only."""
    from airflow.models.pool import Pool
    from airflow.utils.session import create_session
    from sqlalchemy import select

    wanted = sorted({n for n in names if n})
    if not wanted:
        return {}
    with create_session() as session:
        rows = session.execute(select(Pool.pool, Pool.slots).where(Pool.pool.in_(wanted))).all()
    return {pool: int(slots) for pool, slots in rows if slots is not None}


# --- The data and the response (#167) -------------------------------------------------
#
# ``fetch_reliability`` reads the database (read-only, lazy Airflow imports) into plain
# records; ``summarise_reliability`` is pure and builds the response from them:
#
# - ``runs``: list[Run], the finished runs of the last WINDOW_DAYS days, newest first,
#   at most MAX_RUNS. Each has its task counts (``tasks_finished``, ``tasks_retried``).
# - ``tries``: list[Try], every try of every task instance of the newest DETAIL_RUNS
#   runs: current rows and earlier tries, from ``task_instance`` and its history.
# - ``graph``: the latest task graph (``task_graph``); ``graphs`` the graph of each DAG
#   version the detail runs used, by version (``Run.version``).
#
# Each section is a function of these that returns a dict with a ``reason``: None when
# it was worked out, else why not ("no_runs", "not_enough_runs", "no_successful_runs",
# "no_queue_times", ...), so the UI never guesses.

WINDOW_DAYS = 30
MAX_RUNS = 500
DETAIL_RUNS = 60  # runs whose tries are read: keeps a big, busy DAG bounded
FINISHED = ("success", "failed")


def _iso(value: datetime | None) -> str | None:
    """ISO 8601 in UTC; naive datetimes (SQLite) are UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _pct(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 1) if whole > 0 else None


def _newest_first(runs: Iterable[Run]) -> list[Run]:
    """Newest end first; a run whose end is unknown goes last (stable otherwise)."""
    return sorted(runs, key=lambda r: (_ts(r.end) is None, -(_ts(r.end) or 0.0)))


def _last(runs: Sequence[Run], state: str | None = None) -> dict[str, Any] | None:
    for r in runs:
        if state is None or _state(r.state) == state:
            return {"run_id": r.run_id, "state": _state(r.state), "end": _iso(r.end)}
    return None


def _recent_failures(runs: Iterable[Run], now: datetime, days: float) -> int:
    since = _ts(now) - days * 86400
    return sum(
        1 for r in runs if _state(r.state) == "failed" and r.end is not None and _ts(r.end) >= since
    )


@dataclass(frozen=True)
class WindowTotals:
    """Counts over every finished run of the window, read with SQL counts.

    ``runs`` (the records) stop at MAX_RUNS, newest first, to keep the charts of a busy
    DAG bounded; these don't, so the summary strip and the level count every run of the
    last WINDOW_DAYS days however often the DAG runs. ``failed_recently`` counts the
    failed runs that ended in the last ``quiet_days`` days. ``last_success`` and
    ``last_failure`` are the newest of each, and ``first_run_after`` the oldest
    ``run_after``, for the freshness of a DAG with more runs than MAX_RUNS.
    """

    runs: int
    succeeded: int
    failed: int
    tasks_finished: int
    tasks_retried: int
    quiet_days: int
    failed_recently: int
    last_success: Run | None = None
    last_failure: Run | None = None
    first_run_after: datetime | None = None


def schedule_freshness(
    data: Any, runs: Sequence[Run], now: datetime, totals: WindowTotals | None = None
) -> dict[str, Any]:
    """Is the data fresh? ``dagwick.freshness.assess`` (#149) over the window's runs, so
    no query is added: ``data`` is the serialized DAG and ``runs`` the finished runs.

    The last success and the first run are the window's: from ``totals`` when given (every
    run of the window), else from ``runs``. A DAG whose last success is older than the
    window has none here, and is stale once the window's first run is more than two
    intervals old, as ``assess`` does for a DAG that never succeeded.
    """
    from dagwick.freshness import _timestamp, assess, read_schedule

    dag = (data or {}).get("dag") or {}
    successes = [r.end for r in runs if _state(r.state) == "success" and r.end is not None]
    afters = [r.run_after for r in runs if r.run_after is not None]
    if totals is not None:
        last = totals.last_success
        successes = [last.end] if last is not None and last.end is not None else []
        afters = [totals.first_run_after] if totals.first_run_after is not None else []

    def count_finished(since: datetime, until: datetime) -> int:
        lo, hi = _ts(since), _ts(until)
        return sum(
            1
            for r in runs
            if _state(r.run_type) == "scheduled"
            and r.run_after is not None
            and lo < _ts(r.run_after) <= hi
        )

    fresh = assess(
        read_schedule(dag.get("timetable")),
        now=now,
        last_success=max(successes, key=_ts) if successes else None,
        first_run=min(afters, key=_ts) if afters else None,
        start_date=_timestamp(dag.get("start_date")),
        end_date=_timestamp(dag.get("end_date")),
        is_paused=False,
        count_finished=count_finished,
    )
    keys = ("scheduled", "no_schedule_reason", "expected_interval_seconds", "stale")
    return {key: fresh[key] for key in keys}


def summary(
    runs: Sequence[Run],
    now: datetime,
    freshness: Mapping[str, Any] | None = None,
    settings: Mapping[str, Any] | None = None,
    totals: WindowTotals | None = None,
) -> dict[str, Any]:
    """The numbers behind the summary strip (#169): over every run in the window.
    With ``totals`` the counts come from there (every run, past MAX_RUNS); else from
    ``runs``. A run whose task counts weren't read is left out of the retry rate.
    ``freshness`` comes from ``schedule_freshness``; None when the schedule could not
    be read."""
    quiet_days = int(_thresholds(settings)["quiet_days"])
    runs = _newest_first(runs)
    counts = _window_counts(runs, now, quiet_days, totals)
    return {
        "runs": counts.runs,
        "succeeded": counts.succeeded,
        "failed": counts.failed,
        "success_rate": _pct(counts.succeeded, counts.succeeded + counts.failed),
        "tasks_finished": counts.tasks_finished,
        "tasks_retried": counts.tasks_retried,
        "retry_rate": _pct(counts.tasks_retried, counts.tasks_finished),
        "last_run": _last(runs),
        "last_failure": _last(runs, "failed") or _last_of(counts.last_failure),
        "last_success": _last(runs, "success") or _last_of(counts.last_success),
        "quiet_days": quiet_days,
        "failed_recently": counts.failed_recently,
        "freshness": dict(freshness) if freshness is not None else None,
        "reason": None if counts.runs else "no_runs",
    }


def _last_of(run: Run | None) -> dict[str, Any] | None:
    return None if run is None else _last([run])


def _window_counts(
    runs: Sequence[Run], now: datetime, quiet_days: int, totals: WindowTotals | None
) -> WindowTotals:
    """``totals`` when given and counted with the same ``quiet_days``; else the same
    counts from ``runs`` (all of the window's runs when it had at most MAX_RUNS)."""
    if totals is not None and totals.quiet_days == quiet_days:
        return totals
    finished = [r for r in runs if _state(r.state) in FINISHED]
    counted = [r for r in finished if r.tasks_finished is not None and r.tasks_retried is not None]
    computed = WindowTotals(
        runs=len(runs),
        succeeded=sum(1 for r in finished if _state(r.state) == "success"),
        failed=sum(1 for r in finished if _state(r.state) == "failed"),
        tasks_finished=sum(r.tasks_finished or 0 for r in counted),
        tasks_retried=sum(r.tasks_retried or 0 for r in counted),
        quiet_days=quiet_days,
        failed_recently=_recent_failures(finished, now, quiet_days),
    )
    if totals is None:
        return computed
    # Counted with another quiet_days: every count but the recent failures still holds.
    return WindowTotals(
        **{**totals.__dict__, "quiet_days": quiet_days, "failed_recently": computed.failed_recently}
    )


LEVELS = {
    "not_enough_runs": "Not enough runs",
    "unreliable": "Unreliable",
    "at_risk": "At risk",
    "reliable": "Reliable",
}


def _thresholds(settings: Mapping[str, Any] | None) -> dict[str, float]:
    """The level thresholds: ``settings`` (``dagwick.settings.reliability``) over the
    defaults. Other keys of ``settings`` belong to other sections."""
    settings = settings or {}
    return {name: settings.get(name, value) for name, value in DEFAULT_RELIABILITY.items()}


def _percent(value: float) -> str:
    return f"{value:g}%"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _stale_text(last_success: datetime | None, interval: float | None, now: datetime) -> str:
    from dagwick.health import _ago, _every

    if last_success is not None:
        text = f"Last success {_ago(now - _utc(last_success))}"
    else:
        text = f"No successful run in {WINDOW_DAYS} days"
    return f"{text}; it runs {_every(interval)}" if interval else text


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class LevelCounts:
    """What the reliability level is decided from: counts over the window's finished
    runs. The DAG tab counts them from its runs (``reliability_level``), the fleet page
    in a few queries for every DAG at once (``fleet_reliability``), so both apply the
    same rules (``decide_level``) to the same numbers."""

    finished: int  # finished runs (success or failed)
    succeeded: int
    last_failed: bool  # the newest finished run failed
    recent_failures: int  # failed runs that ended in the last quiet_days
    tasks_finished: int = 0  # task instances that finished in those runs ...
    tasks_retried: int = 0  # ... and of them, the ones that took more than one try
    stale: bool = False  # the data is stale (``freshness.is_stale``); never without a schedule
    last_success: datetime | None = None  # for the stale reason's text
    interval: float | None = None  # expected seconds between runs, for that text too


def decide_level(
    counts: LevelCounts, now: datetime, settings: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Can I rely on this DAG? Reliable, at risk or unreliable (#169). Never scored.

    The first rule that matches wins:

    1. Not enough runs: fewer than ``min_runs`` finished runs in the window.
    2. Unreliable: the last finished run failed, the success rate is below
       ``unreliable_success``, or the data is stale (``freshness``, #149; a DAG
       without a schedule is never stale).
    3. Reliable: success rate at least ``reliable_success``, retry rate below
       ``reliable_retry_rate`` and no failed run in the last ``quiet_days``.
    4. At risk: everything else.

    ``reasons`` say why, as codes plus text, every matching one (for Reliable, the
    rules it passed).
    """
    th = _thresholds(settings)
    success_rate = _pct(counts.succeeded, counts.finished)
    retry_rate = _pct(counts.tasks_retried, counts.tasks_finished)
    quiet_days = int(th["quiet_days"])

    def result(level: str, reasons: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "level": level,
            "label": LEVELS[level],
            "reasons": reasons,
            "thresholds": th,
            "reason": "not_enough_runs" if level == "not_enough_runs" else None,
        }

    def why(code: str, text: str) -> dict[str, str]:
        return {"code": code, "text": text}

    min_runs = int(th["min_runs"])
    if counts.finished < min_runs:
        return result(
            "not_enough_runs",
            [
                why(
                    "not_enough_runs",
                    f"{_plural(counts.finished, 'finished run')} in {WINDOW_DAYS} days; "
                    f"{min_runs} needed",
                )
            ],
        )

    unreliable = []
    if counts.last_failed:
        unreliable.append(why("last_run_failed", "The last run failed"))
    if success_rate is not None and success_rate < th["unreliable_success"]:
        unreliable.append(
            why(
                "low_success_rate",
                f"{_percent(success_rate)} of runs succeeded "
                f"(below {_percent(th['unreliable_success'])})",
            )
        )
    if counts.stale:
        unreliable.append(why("stale", _stale_text(counts.last_success, counts.interval, now)))
    if unreliable:
        return result("unreliable", unreliable)

    passed, failed = [], []
    rate_text = f"{_percent(success_rate)} of runs succeeded"
    if success_rate >= th["reliable_success"]:
        passed.append(why("success_rate", rate_text))
    else:
        failed.append(
            why("success_rate", f"{rate_text} (reliable needs {_percent(th['reliable_success'])})")
        )
    if retry_rate is None or retry_rate < th["reliable_retry_rate"]:
        if retry_rate is not None:
            passed.append(why("retry_rate", f"{_percent(retry_rate)} of tasks retried"))
    else:
        failed.append(why("retry_rate", f"{_percent(retry_rate)} of tasks retried"))
    days = _plural(quiet_days, "day")
    if counts.recent_failures:
        failed.append(
            why(
                "recent_failure",
                f"{_plural(counts.recent_failures, 'failed run')} in the last {days}",
            )
        )
    else:
        passed.append(why("recent_failure", f"No failed run in the last {days}"))
    return result("at_risk", failed) if failed else result("reliable", passed)


def reliability_level(
    runs: Sequence[Run],
    tries: Sequence[Try],
    now: datetime,
    settings: Mapping[str, Any] | None,
    freshness: Mapping[str, Any] | None = None,
    totals: WindowTotals | None = None,
) -> dict[str, Any]:
    """The reliability level of a DAG from its window's runs (``decide_level`` has the
    rules). With ``totals`` the counts cover every run of the window, past MAX_RUNS.
    ``tries`` is unused: the retry rate comes from the runs' counts, which cover the
    whole window. A run whose task counts weren't read is left out of it."""
    th = _thresholds(settings)
    finished = [r for r in _newest_first(runs) if _state(r.state) in FINISHED]
    window = _window_counts(finished, now, int(th["quiet_days"]), totals)
    fresh = freshness or {}
    last_success = next((r for r in finished if _state(r.state) == "success"), None)
    last_success = last_success or window.last_success
    counts = LevelCounts(
        finished=window.succeeded + window.failed,
        succeeded=window.succeeded,
        last_failed=bool(finished) and _state(finished[0].state) == "failed",
        recent_failures=window.failed_recently,
        tasks_finished=window.tasks_finished,
        tasks_retried=window.tasks_retried,
        stale=bool(fresh.get("stale")) and not fresh.get("no_schedule_reason"),
        last_success=None if last_success is None else last_success.end,
        interval=fresh.get("expected_interval_seconds"),
    )
    return decide_level(counts, now, settings)


# --- Duration drift (#171) ---------------------------------------------------------

MIN_RUNS_FOR_TREND = 3  # successful runs each period needs before two periods are compared
# Stable: the typical run changed by less than this share of the prior one AND by less
# than STABLE_SECONDS. Both, so a 2-minute job isn't "stable" after +25 s, and a 3-hour
# job isn't "drifting" after +40 s.
STABLE_PCT = 10.0
STABLE_SECONDS = 30.0
DRIFT_ROWS = 3  # contributors drawn; the rest are summed into one "others" row
MIN_CONTRIBUTION_SECONDS = 0.5  # a contribution or remainder below this isn't drawn
WHOLE_SHARE = 0.9  # one task with this share of the change "accounts for the whole" of it
MAIN_SHARE = 0.5  # ... with this share, it accounts for that much of it
WAITING_SHARE = 0.4  # waiting with this share of the change gets the takeaway
CHANGE_POINT_SHARE = 0.7  # a change point is shown when it explains this share of the change
MIN_CHANGE_POINT_DAYS = 2  # days with runs each side of a change point

Component = tuple[str, str | None]  # ("task" | "retries", task_id) or ("waiting" | "gaps", None)
WAITING: Component = ("waiting", None)
GAPS: Component = ("gaps", None)


def run_components(
    run: Run, run_chains: Mapping[Key, Sequence[Try]], graph: Graph
) -> dict[Component, float]:
    """One successful run's duration, split along its critical path (#170), in seconds.

    Walk the path in order, from the run's start. Each path task's span, from when the
    task before it ended to when it ended, splits into: ``waiting`` (#168: scheduling
    delay and queue wait of its tries), ``retries`` on it (``retry_overhead``), its own
    ``task`` time (the rest from its first start: its final try's run time), and
    ``gaps`` (the scheduler's own latency before it was ready to queue, and after the
    last path task until the run ended). The parts add up to the run's duration
    exactly. A mapped task is the instance that held the run up (``held_up``).
    Empty when the run has no start, end or tries.
    """
    origin, end = _ts(run.start), _ts(run.end)
    if origin is None or end is None or not run_chains:
        return {}
    nodes = _nodes(run_chains)
    parts: dict[Component, float] = defaultdict(float)
    cursor = origin
    for task_id in path_of(run_chains, graph):
        chain = held_up(nodes[task_id].instances)
        first, done = _first_start(chain), _finish(chain)[0]
        before = first - cursor  # from when it could start, roughly, to its first start
        first_wait = waiting(chain[0])
        wait = min(first_wait.total, max(before, 0.0)) if first_wait else 0.0
        later = sum(w.total for w in map(waiting, chain[1:]) if w is not None)
        retried = retry_overhead(chain)
        parts[WAITING] += wait + later
        parts[GAPS] += before - wait
        parts[("retries", task_id)] += retried
        parts[("task", task_id)] += done - first - retried - later
        cursor = done
    parts[GAPS] += end - cursor
    return {k: v for k, v in parts.items() if k[0] != "retries" or v}


def _duration(run: Run) -> float | None:
    start, end = _ts(run.start), _ts(run.end)
    return None if start is None or end is None else end - start


def _periods(
    ok: Sequence[Run], detailed: Collection[str], now: datetime
) -> tuple[str, list[Run], list[Run]] | None:
    """The two periods to compare: ("days", prior, recent) or ("runs", older, newer).

    By days when both the last RECENT_DAYS and the rest of the window have
    MIN_RUNS_FOR_TREND successful runs with tries: the header compares all their
    successful runs. Otherwise (a busy DAG, whose detail runs are all recent) the
    successful runs with tries, split in two halves by when they ended, the older half
    one run larger when odd. None when there aren't enough runs for either.
    """
    since = (_ts(now) or 0.0) - RECENT_DAYS * 86400
    recent = [r for r in ok if (_ts(r.end) or 0.0) >= since]
    prior = [r for r in ok if (_ts(r.end) or 0.0) < since]
    if all(sum(r.run_id in detailed for r in p) >= MIN_RUNS_FOR_TREND for p in (prior, recent)):
        return "days", prior, recent
    with_tries = sorted((r for r in ok if r.run_id in detailed), key=lambda r: _ts(r.end) or 0.0)
    if len(with_tries) < 2 * MIN_RUNS_FOR_TREND:
        return None
    half = (len(with_tries) + 1) // 2
    return "runs", with_tries[:half], with_tries[half:]


def _period(runs: Sequence[Run], detail: int) -> dict[str, Any]:
    ends = [r.end for r in runs if r.end is not None]
    return {
        "runs": len(runs),
        "detail_runs": detail,
        "typical_seconds": round(
            statistics.median(d for r in runs if (d := _duration(r)) is not None), 1
        ),
        "from": _iso(min(ends, key=_ts)) if ends else None,  # naive (SQLite) and aware mix
        "to": _iso(max(ends, key=_ts)) if ends else None,
    }


def change_point(runs: Sequence[Run], change: float) -> dict[str, Any] | None:
    """The first day of the new level ("slower since 26 Nov"), or None.

    Daily medians of the successful runs' durations (by the UTC day they ended), split
    in two where each side is closest to its own median (least absolute deviation),
    with at least MIN_CHANGE_POINT_DAYS days each side. Shown only when the step
    between the two sides' medians explains at least CHANGE_POINT_SHARE of ``change``
    (and not much more: the same share the other way).
    """
    days: dict[str, list[float]] = defaultdict(list)
    for r in runs:
        took = _duration(r)
        if took is not None and r.end is not None:
            days[datetime.fromtimestamp(_ts(r.end) or 0.0, timezone.utc).date().isoformat()].append(
                took
            )
    ordered = sorted(days)
    medians = [statistics.median(days[d]) for d in ordered]
    if not change or len(medians) < 2 * MIN_CHANGE_POINT_DAYS:
        return None

    def cost(xs: Sequence[float]) -> float:
        m = statistics.median(xs)
        return sum(abs(x - m) for x in xs)

    split = min(
        range(MIN_CHANGE_POINT_DAYS, len(medians) - MIN_CHANGE_POINT_DAYS + 1),
        key=lambda k: (cost(medians[:k]) + cost(medians[k:]), k),
    )
    step = statistics.median(medians[split:]) - statistics.median(medians[:split])
    share = step / change
    if not CHANGE_POINT_SHARE <= share <= 1 / CHANGE_POINT_SHARE:
        return None
    return {"date": ordered[split], "explains_pct": round(share * 100)}


def _row(kind: str, task_id: str | None, seconds: float, **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "task_id": task_id, "seconds": round(seconds, 1), **extra}


def _drift_takeaway(rows: Sequence[Mapping[str, Any]], change: float, tasks: int) -> dict[str, Any]:
    """One sentence on what caused the change: one task, waiting, or nothing in
    particular. ``tasks`` is how many tasks' time moved the same way as the change."""
    word = "slowdown" if change > 0 else "speed-up"
    named = [r for r in rows if r["kind"] in ("task", "retries", "waiting", "gaps")]
    top = named[0] if named else None
    share = top["seconds"] / change if top else 0.0
    by_name = {
        "task": "`{}` accounts for",
        "retries": "Retries on `{}` account for",
        "gaps": "Time between tasks accounts for",
        "waiting": "Waiting in the queue accounts for",
    }
    if top and share >= WHOLE_SHARE:
        lead = by_name[top["kind"]].format(top["task_id"])
        return {"kind": "whole", "task_id": top["task_id"], "text": f"{lead} the whole {word}."}
    wait = next((r for r in named if r["kind"] == "waiting"), None)
    if wait and wait["seconds"] / change >= WAITING_SHARE and (top is wait or share < MAIN_SHARE):
        pct = round(wait["seconds"] / change * 100)
        amount = "Half" if 45 <= pct <= 55 else f"{pct} %"
        text = f"{amount} of the {word} is time waiting in the queue."
        return {"kind": "waiting", "task_id": None, "text": text}
    if top and share >= MAIN_SHARE:
        lead = by_name[top["kind"]].format(top["task_id"])
        return {
            "kind": "main",
            "task_id": top["task_id"],
            "text": f"{lead} {round(share * 100)} % of the {word}.",
        }
    return {
        "kind": "spread",
        "task_id": None,
        "text": f"No single task: the {word} is spread across {tasks} tasks.",
    }


def _no_drift(reason: str) -> dict[str, Any]:
    return {
        "periods": None,
        "change_seconds": None,
        "change_pct": None,
        "stable": False,
        "rows": [],
        "takeaway": None,
        "change_point": None,
        "reason": reason,
    }


def duration_drift(
    runs: Sequence[Run],
    tries: Sequence[Try],
    graph: Graph,
    now: datetime,
    settings: Mapping[str, Any] | None = None,
    graphs: Mapping[str, Graph] | None = None,
) -> dict[str, Any]:
    """The change in the typical run and what caused it (#171).

    The typical run is the median duration of a period's successful runs; ``periods``
    says which two are compared (``_periods``). The change is split into contributors:
    each run's duration is split along its critical path (``run_components``), and a
    contributor's share is the median of its part over the recent period's runs minus
    over the prior period's (0 in a run where it isn't on the path, so a slower task
    off the path contributes nothing). Medians don't add up exactly, so ``rows`` end
    with what is ``unattributed``: the rows always add up to ``change_seconds``.

    ``rows``: the DRIFT_ROWS largest contributors (by size), then ``others`` (the rest,
    summed, with their ``count``), then ``unattributed``; a contributor carries its
    ``prior_seconds`` and ``recent_seconds`` medians. ``stable`` is True when the change
    is under STABLE_PCT % and under STABLE_SECONDS. ``change_point`` (by days only) is
    the day the new level started, when one explains the change. ``reason`` is None,
    "no_runs" or "not_enough_runs". ``runs`` are the window's runs and ``tries`` the
    detail runs' tries; ``graphs`` the task graphs of older DAG versions.
    """
    if not runs:
        return _no_drift("no_runs")
    ok = [r for r in runs if _state(r.state) == "success" and _duration(r) is not None]
    by_run = _by_run(chains(tries, ok))
    picked = _periods(ok, {r for r, c in by_run.items() if c}, now)
    if picked is None:
        return _no_drift("not_enough_runs")
    kind, prior, recent = picked

    parts = [
        [
            run_components(r, by_run[r.run_id], _graph_for(r, graph, graphs))
            for r in period
            if by_run.get(r.run_id)
        ]
        for period in (prior, recent)
    ]
    before, after = _period(prior, len(parts[0])), _period(recent, len(parts[1]))
    change = after["typical_seconds"] - before["typical_seconds"]
    pct = round(change / before["typical_seconds"] * 100, 1) if before["typical_seconds"] else None

    def median(runs_parts: Sequence[Mapping[Component, float]], key: Component) -> float:
        return statistics.median(p.get(key, 0.0) for p in runs_parts)

    keys = sorted({k for p in parts[0] + parts[1] for k in p}, key=lambda k: (k[0], k[1] or ""))
    moved = {k: (median(parts[0], k), median(parts[1], k)) for k in keys}
    contributions = sorted(
        # Under half a second is noise: no row (it ends up in what's unattributed).
        ((k, b - a) for k, (a, b) in moved.items() if abs(b - a) >= MIN_CONTRIBUTION_SECONDS),
        key=lambda kc: (-abs(kc[1]), kc[0][0], kc[0][1] or ""),
    )
    rows = [
        _row(
            k[0], k[1], c, prior_seconds=round(moved[k][0], 1), recent_seconds=round(moved[k][1], 1)
        )
        for k, c in contributions[:DRIFT_ROWS]
    ]
    rest = contributions[DRIFT_ROWS:]
    if rest and abs(sum(c for _, c in rest)) >= MIN_CONTRIBUTION_SECONDS:
        rows.append(_row("others", None, sum(c for _, c in rest), count=len(rest)))
    remainder = change - sum(r["seconds"] for r in rows)
    if abs(remainder) >= MIN_CONTRIBUTION_SECONDS:
        rows.append(_row("unattributed", None, remainder))
    elif rows:  # rounding: keep the rows adding up to the change, to the tenth
        rows[0]["seconds"] = round(rows[0]["seconds"] + remainder, 1)

    stable = abs(change) < STABLE_SECONDS and (pct is None or abs(pct) < STABLE_PCT)
    same_way = sum(
        1 for k, c in contributions if k[0] == "task" and c * change > 0 and abs(c) >= 1.0
    )
    return {
        "periods": {"kind": kind, "recent_days": RECENT_DAYS, "prior": before, "recent": after},
        "change_seconds": round(change, 1),
        "change_pct": pct,
        "stable": stable,
        "rows": rows,
        "takeaway": None if stable or not change else _drift_takeaway(rows, change, same_way),
        "change_point": None if stable or kind != "days" else change_point(ok, change),
        "reason": None,
    }


# --- Retry outcomes (#172) --------------------------------------------------------------

FAILING = "failing"
FLAKY = "flaky"
OCCASIONAL = "occasional"
# A task that retried in at least this share of the runs it ran in is Flaky, not
# Occasional. One run in ten is the point where a retry stops being bad luck: on a
# daily DAG it is a retry every week and a half, often enough to recur in the window.
FLAKY_SHARE_PCT = 10.0
# ... or that retried at least this many times (task instances), whatever the share.
# A busy DAG (hourly, or a mapped task) can stay under 10 % and still retry every
# few days; three times rules out a coincidence.
FLAKY_MIN_RETRIES = 3
MAX_MARKS = 20  # marks sent per task, newest; the UI says "+N" for the rest
_OUTCOMES = {"success": "recovered", "failed": "exhausted"}
_NEVER_OUTCOMES = frozenset({"skipped", "upstream_failed"})


def classify(retried: int, exhausted: int, retried_runs: int, runs: int) -> str:
    """Failing, Flaky or Occasional, for a task that retried at least once.

    - Failing: at least one instance used up its retries and failed. Its retries don't
      help; they only add time before the failure.
    - Flaky: none exhausted, and it retried in at least FLAKY_SHARE_PCT % of the runs it
      ran in, or at least FLAKY_MIN_RETRIES times. Retries hide it: the run ends green.
    - Occasional: everything else, a rare one-off.
    """
    if exhausted:
        return FAILING
    if retried >= FLAKY_MIN_RETRIES or (runs and retried_runs / runs * 100 >= FLAKY_SHARE_PCT):
        return FLAKY
    return OCCASIONAL


def _sort_key(t: Try) -> tuple[float, int]:
    return (t.seconds[2] or 0.0, t.try_number)


def flaky_runs(runs: Iterable[Run]) -> dict[str, int] | None:
    """Failed runs followed by a successful run of the same DAG version: nothing in the
    code changed, so the failure came and went by itself.

    Runs are taken in the order they ended. A pair where either run's version is
    unknown is left out; None when no run records its version (the UI skips the line).
    """
    ordered = sorted((r for r in runs if r.end is not None), key=lambda r: _ts(r.end) or 0.0)
    if not any(r.version for r in ordered):
        return None
    recovered = sum(
        1
        for a, b in pairwise(ordered)
        if _state(a.state) == "failed"
        and _state(b.state) == "success"
        and a.version is not None
        and a.version == b.version
    )
    failed = sum(1 for r in ordered if _state(r.state) == "failed")
    return {"recovered": recovered, "failed": failed}


def retry_outcomes(
    runs: Sequence[Run], tries: Sequence[Try], now: datetime, settings: Mapping[str, Any]
) -> dict[str, Any]:
    """Per task, whether retries recovered it or ran out (#172): flaky tasks apart from
    failing ones, and what their retries cost.

    ``runs`` are the window's runs (for the flaky-run count) and ``tries`` the tries of
    the detail runs. A task instance retried when its final try came after an
    automatic retry: ``chains`` drops the tries before a manual clear, so a cleared
    task that then passed first time didn't retry. Its outcome is its final try's
    state: success recovered, failed exhausted. An instance that ended skipped or
    upstream_failed never ran its last try, so it is no outcome. Mapped tasks count
    per map index and are grouped per task_id. ``overhead_seconds`` is #168's retry
    overhead (``retry_overhead``) summed over the task's retried instances.

    Rows are Failing first, then by overhead. ``reason`` is "no_runs" or None; an
    empty ``tasks`` means no task needed a retry.
    """
    runs = list(runs)
    if not runs:
        return {"tasks": [], "flaky_runs": None, "reason": "no_runs"}
    last_state: dict[Key, tuple[int, str | None]] = {}
    for t in tries:
        key = (t.run_id, t.task_id, t.map_index)
        if key not in last_state or t.try_number >= last_state[key][0]:
            last_state[key] = (t.try_number, _state(t.state))

    ran_in: dict[str, set[str]] = defaultdict(set)
    retried: dict[str, list[tuple[Key, list[Try], str]]] = defaultdict(list)
    for key, chain in chains(tries, runs).items():
        run_id, task_id, _ = key
        ran_in[task_id].add(run_id)
        outcome = _OUTCOMES.get(_state(chain[-1].state) or "")
        if len(chain) < 2 or outcome is None or last_state[key][1] in _NEVER_OUTCOMES:
            continue
        retried[task_id].append((key, chain, outcome))

    rows = []
    for task_id, instances in retried.items():
        instances.sort(key=lambda item: _sort_key(item[1][-1]))
        outcomes = [outcome for _, _, outcome in instances]
        exhausted = outcomes.count("exhausted")
        retried_runs = len({key[0] for key, _, _ in instances})
        task_runs = len(ran_in[task_id])
        mapped = {key[2] for key, _, _ in instances if key[2] >= 0}
        (run_id, _, map_index), chain, _ = instances[-1]
        rows.append(
            {
                "task_id": task_id,
                "pattern": classify(len(instances), exhausted, retried_runs, task_runs),
                "retried": len(instances),
                "recovered": len(instances) - exhausted,
                "exhausted": exhausted,
                "retried_runs": retried_runs,
                "runs": task_runs,
                "mapped": len(mapped) or None,
                "overhead_seconds": round(sum(retry_overhead(c) for _, c, _ in instances), 1),
                "marks": [
                    {"outcome": outcome, "run_id": key[0], "map_index": key[2]}
                    for key, _, outcome in instances[-MAX_MARKS:]
                ],
                "latest": {
                    "run_id": run_id,
                    "map_index": map_index,
                    "try_number": chain[-1].try_number,
                },
            }
        )
    rows.sort(key=lambda r: (r["pattern"] != FAILING, -r["overhead_seconds"], r["task_id"]))
    return {"tasks": rows, "flaky_runs": flaky_runs(runs), "reason": None}


def _versions(
    detail: Sequence[Run], graph_version: str | None, graphs: Mapping[str, Graph]
) -> dict[str, int]:
    """How many detail runs were read against which task graph."""
    counts = {"latest": 0, "older": 0, "unknown": 0}
    for r in detail:
        if r.version is None or (r.version != graph_version and r.version not in graphs):
            counts["unknown"] += 1  # drawn with the latest graph
        elif r.version == graph_version:
            counts["latest"] += 1
        else:
            counts["older"] += 1
    return counts


def summarise_reliability(
    runs: Iterable[Run],
    tries: Iterable[Try],
    graph: Graph,
    now: datetime,
    settings: Mapping[str, Any] | None = None,
    *,
    graphs: Mapping[str, Graph] | None = None,
    graph_version: str | None = None,
    limits: Limits | None = None,
    pools: Mapping[str, int] | None = None,
    freshness: Mapping[str, Any] | None = None,
    paused: bool | None = None,
    totals: WindowTotals | None = None,
) -> dict[str, Any]:
    """The ``/dagwick/api/reliability`` response from plain records: no database.

    ``runs`` are the window's finished runs and ``tries`` the tries of the newest
    DETAIL_RUNS of them (others are ignored). The summary strip and the level count
    every run: ``totals`` when given (``read_reliability`` reads at most MAX_RUNS runs
    and counts the rest with SQL), else all of ``runs``. The charts (duration drift,
    retry outcomes) use the newest MAX_RUNS of them. ``graph`` is the latest task graph, of
    DAG version ``graph_version``; ``graphs`` the graphs of the versions runs used.
    ``limits`` and ``pools`` only feed the time-lost hints. ``settings`` holds section
    thresholds (``dagwick.settings.reliability`` for the level) and ``freshness`` is
    ``schedule_freshness`` (None: unknown, never stale). ``paused`` is whether the DAG
    is paused now (None: unknown), for the panel's note. Durations are seconds,
    timestamps ISO 8601 UTC.
    """
    settings = settings or {}
    graphs = graphs or {}
    every = _newest_first(runs)
    runs = every[:MAX_RUNS]
    detail = runs[:DETAIL_RUNS]
    ids = {r.run_id for r in detail}
    detail_tries = [t for t in tries if t.run_id in ids]
    paths = run_paths(detail, detail_tries, graph, graphs)
    window_runs = totals.runs if totals is not None else len(every)
    return {
        "window": {
            "days": WINDOW_DAYS,
            "runs": window_runs,
            "chart_runs": len(runs),
            "detail_runs": len(detail),
            "truncated": window_runs > len(runs),  # the charts use the newest MAX_RUNS
            "generated_at": _iso(now),
            "graph_version": graph_version,
            "graph_versions": _versions(detail, graph_version, graphs),
            "paused": paused,
        },
        "level": reliability_level(every, detail_tries, now, settings, freshness, totals),
        "summary": summary(every, now, freshness, settings, totals),
        "critical_path": critical_path(detail, detail_tries, graph, now, graphs),
        "drift": duration_drift(runs, detail_tries, graph, now, settings, graphs),
        "retries": retry_outcomes(runs, detail_tries, now, settings),
        "time_lost": time_lost(detail, detail_tries, paths, window_runs, limits, pools),
    }


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _try_columns(model: Any) -> list[Any]:
    """The columns read for each try, in ``Try``'s order; NULL where this Airflow
    version doesn't have one (``scheduled_dttm`` is newer than some 3.x rows)."""
    from sqlalchemy import null

    names = (
        "run_id",
        "task_id",
        "map_index",
        "try_number",
        "state",
        "start_date",
        "end_date",
        "queued_dttm",
        "scheduled_dttm",
        "max_tries",
        "pool",
        "pool_slots",
        "operator",
    )
    return [getattr(model, name, null()) for name in names]


def _try(row: Sequence[Any], rescheduled: bool = False, first_poke: Any = None) -> Try:
    run_id, task_id, map_index, number, state, start, end, queued, scheduled = row[:9]
    max_tries, pool, slots, operator = row[9:13]
    return Try(
        run_id=run_id,
        task_id=task_id,
        try_number=int(number or 0),
        state=_state(state),
        start=start,
        end=end,
        queued=queued,
        scheduled=scheduled,
        map_index=-1 if map_index is None else int(map_index),
        max_tries=None if max_tries is None else int(max_tries),
        pool=pool,
        pool_slots=int(slots or 1),
        rescheduled=rescheduled,
        first_poke=first_poke if rescheduled else None,
        operator=operator,
    )


@dataclass(frozen=True)
class Records:
    """Everything ``summarise_reliability`` needs about one DAG, as ``read_reliability``
    read it: plain records, so they can be saved as a fixture and summarised again."""

    runs: list[Run]
    tries: list[Try]
    graph: Graph
    now: datetime
    graphs: Mapping[str, Graph] = field(default_factory=dict)
    graph_version: str | None = None
    limits: Limits = field(default_factory=Limits)
    pools: Mapping[str, int] = field(default_factory=dict)
    freshness: Mapping[str, Any] | None = None
    paused: bool | None = None
    totals: WindowTotals | None = None  # every run of the window, when past MAX_RUNS

    def summarise(self, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return summarise_reliability(
            self.runs,
            self.tries,
            self.graph,
            self.now,
            settings,
            graphs=self.graphs,
            graph_version=self.graph_version,
            limits=self.limits,
            pools=self.pools,
            freshness=self.freshness,
            paused=self.paused,
            totals=self.totals,
        )


def fetch_reliability(dag_id: str, now: datetime | None = None) -> dict[str, Any] | None:
    """A DAG's ``/reliability`` response: ``read_reliability``, then summarised with the
    thresholds from Airflow's configuration. None when the DAG has no serialized version."""
    from dagwick.settings import reliability as reliability_settings
    from dagwick.settings import reliability_cache_seconds

    settings = reliability_settings()
    quiet_days = int(_thresholds(settings)["quiet_days"])
    records = read_reliability(
        dag_id, now, quiet_days=quiet_days, cache_seconds=reliability_cache_seconds()
    )
    return None if records is None else records.summarise(settings)


def read_reliability(
    dag_id: str,
    now: datetime | None = None,
    *,
    quiet_days: int | None = None,
    cache_seconds: float = 0,
) -> Records | None:
    """Read a DAG's runs, tries and task graphs (read-only) as plain records.

    The newest MAX_RUNS runs are read as records. When the window has more, its counts
    come from ``read_totals`` (``quiet_days`` for the recent failures; default the
    level's), so the summary and the level still cover every run.

    A fixed number of queries, none per run or per task: the runs with their task counts;
    the detail runs' tries from ``task_instance`` (with pool sizes and reschedules);
    their earlier tries from ``task_instance_history`` where this Airflow has it (3.4
    keeps them as archived ``task_instance`` rows, read by the query before); and the
    serialized DAG of the latest version and of each version the detail runs used,
    with whether the DAG is paused. None when the DAG has no serialized version.
    """
    from airflow.models.dag import DagModel
    from airflow.models.dagrun import DagRun
    from airflow.models.pool import Pool
    from airflow.models.serialized_dag import SerializedDagModel
    from airflow.models.taskinstance import TaskInstance
    from airflow.utils.session import create_session
    from sqlalchemy import and_, case, func, null, or_, select

    try:
        from airflow.models.taskinstancehistory import TaskInstanceHistory
    except ImportError:  # Airflow 3.4: earlier tries are archived task_instance rows
        TaskInstanceHistory = None
    try:
        from airflow.models.taskreschedule import TaskReschedule
    except ImportError:
        TaskReschedule = None

    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=WINDOW_DAYS)
    ti = TaskInstance
    run_after = getattr(DagRun, "run_after", None) or DagRun.logical_date
    version = getattr(DagRun, "created_dag_version_id", null())
    newest_runs = (
        select(
            DagRun.run_id.label("run_id"),
            DagRun.state.label("state"),
            DagRun.start_date.label("start_date"),
            DagRun.end_date.label("end_date"),
            version.label("version"),
            DagRun.run_type.label("run_type"),
            DagRun.queued_at.label("queued_at"),
            run_after.label("run_after"),
        )
        .where(
            DagRun.dag_id == dag_id,
            DagRun.state.in_(FINISHED),
            DagRun.end_date >= since,
        )
        .order_by(DagRun.end_date.desc())
        .limit(MAX_RUNS)
        .subquery()
    )
    n = newest_runs.c
    current = [ti.dag_id == dag_id, ti.run_id == n.run_id, ti.state.in_(FINISHED)]
    if hasattr(ti, "working_set"):  # 3.4: only the live try of each instance
        current.append(ti.working_set.is_(True))

    with create_session() as session:
        rows = session.execute(
            # One pass over the runs' task instances for both counts.
            select(*n, func.count(ti.id), func.sum(case((ti.try_number > 1, 1), else_=0)))
            .select_from(newest_runs)
            .outerjoin(ti, and_(*current))
            .group_by(*n)
            .order_by(n.end_date.desc())
        ).all()
        totals = None
        if len(rows) >= MAX_RUNS:  # more runs than the records hold: count them all
            if quiet_days is None:
                quiet_days = int(DEFAULT_RELIABILITY["quiet_days"])
            totals = read_totals(session, dag_id, now, quiet_days, cache_seconds)
        raw_versions = {_text(row[4]): row[4] for row in rows[:DETAIL_RUNS] if row[4] is not None}
        runs = [
            Run(
                run_id=run_id,
                state=_state(state) or "",
                start=start,
                end=end,
                version=_text(ver),
                run_type=_state(run_type),
                queued=queued,
                run_after=after,
                tasks_finished=None if n is None else int(n),
                tasks_retried=None if r is None else int(r),
            )
            for run_id, state, start, end, ver, run_type, queued, after, n, r in rows
        ]
        ids = [r.run_id for r in runs[:DETAIL_RUNS]]

        tries: list[Try] = []
        pools: dict[str, int] = {}
        if ids:
            extra: list[Any] = [Pool.slots]
            if TaskReschedule is not None and hasattr(TaskReschedule, "ti_id"):
                pokes = select(TaskReschedule.ti_id).where(TaskReschedule.ti_id == ti.id)
                extra += [
                    pokes.exists().correlate(ti),
                    select(func.min(TaskReschedule.start_date))
                    .where(TaskReschedule.ti_id == ti.id)
                    .correlate(ti)
                    .scalar_subquery(),
                ]
            for row in session.execute(
                select(*_try_columns(ti), *extra)
                .outerjoin(Pool, Pool.pool == ti.pool)
                .where(ti.dag_id == dag_id, ti.run_id.in_(ids))
                # 3.4 hides archived (earlier) tries from ORM queries unless asked.
                .execution_options(include_all_attempts=True)
            ).all():
                slots = row[13]
                if row[10] and slots is not None:
                    pools[row[10]] = int(slots)
                rescheduled = bool(row[14]) if len(row) > 14 else False
                tries.append(_try(row, rescheduled, row[15] if len(row) > 15 else None))
            if TaskInstanceHistory is not None:
                tih = TaskInstanceHistory
                tries += [
                    _try(row)
                    for row in session.execute(
                        select(*_try_columns(tih)).where(tih.dag_id == dag_id, tih.run_id.in_(ids))
                    ).all()
                ]

        sdm = SerializedDagModel
        used = list(raw_versions.values())  # as stored (a UUID), not as text
        newest = select(func.max(sdm.created_at)).where(sdm.dag_id == dag_id).scalar_subquery()
        wanted = [sdm.created_at == newest]
        if used:
            wanted.append(sdm.dag_version_id.in_(used))
        found = session.execute(
            select(sdm, DagModel.is_paused)
            .outerjoin(DagModel, DagModel.dag_id == sdm.dag_id)
            .where(sdm.dag_id == dag_id, or_(*wanted))
            .order_by(sdm.created_at.desc())
        ).all()
        if not found:
            return None
        stored = [row[0] for row in found]
        paused = None if found[0][1] is None else bool(found[0][1])
        latest = stored[0].data
        latest_version = _text(stored[0].dag_version_id)
        graphs = {_text(s.dag_version_id): task_graph(s.data) for s in stored[1:]}

    try:
        fresh = schedule_freshness(latest, runs, now, totals)
    except Exception:  # a timetable we cannot read must not hide the rest of the panel
        log.exception("dagwick: could not read the schedule of DAG %s", dag_id)
        fresh = None
    return Records(
        runs,
        tries,
        task_graph(latest),
        now,
        graphs={v: g for v, g in graphs.items() if v is not None},
        graph_version=latest_version,
        limits=concurrency_limits(latest),
        pools=pools,
        freshness=fresh,
        paused=paused,
        totals=totals,
    )


# One day of a DAG's window: its runs (how many, first and last end) and their counts.
_Day = tuple[tuple[Any, ...], tuple[int, int]]


class TaskCounts:
    """Per DAG, the task instances that finished in its window's runs and how many of
    them were retried, kept for a while in this process.

    Counting them reads every task instance of the window, by far the most expensive
    read here, for a rate that barely moves within minutes. Everything else (runs, last
    success, last failure) is always read live. Kept per DAG, never per response: a
    caller only ever gets the DAGs it asks for, and it asks for the ones its user may
    read. One thread counts at a time, so requests that arrive together count once.
    When the time is up, only the days whose runs changed are counted again.
    """

    def __init__(self, max_entries: int = 5000) -> None:
        self._data: dict[str, tuple[float, tuple[int, int]]] = {}  # dag_id -> (when, counts)
        self._lock = threading.Lock()  # guards _data, never held during a query
        self._days: dict[str, dict[str, _Day]] = {}  # only used while holding _counting
        self._counting = threading.Lock()
        self._max = max_entries

    def get(
        self, session: Any, dag_ids: Sequence[str], since: datetime, ttl: float = 0
    ) -> dict[str, tuple[int, int]]:
        """dag_id -> (finished, retried), at most ``ttl`` seconds old; 0 always counts."""
        if not dag_ids:
            return {}
        if ttl <= 0:
            return self._count(session, dag_ids, since)
        fresh = self._fresh(dag_ids, ttl)
        if len(fresh) == len(set(dag_ids)):
            return fresh  # without waiting for a thread that counts other DAGs
        with self._counting:
            fresh = self._fresh(dag_ids, ttl)  # another thread may just have counted them
            missing = [dag_id for dag_id in dict.fromkeys(dag_ids) if dag_id not in fresh]
            if missing:
                counted = self._refresh(session, missing, since)
                self._keep(counted)
                fresh |= counted
        return fresh

    def _fresh(self, dag_ids: Sequence[str], ttl: float) -> dict[str, tuple[int, int]]:
        oldest = time.monotonic() - ttl
        with self._lock:
            hits = {dag_id: self._data.get(dag_id) for dag_id in dag_ids}
        return {dag_id: hit[1] for dag_id, hit in hits.items() if hit and hit[0] > oldest}

    def _keep(self, counted: Mapping[str, tuple[int, int]]) -> None:
        when = time.monotonic()
        with self._lock:
            for dag_id, counts in counted.items():
                self._data.pop(dag_id, None)  # re-added last: the oldest go first
                self._data[dag_id] = (when, counts)
            while len(self._data) > self._max:
                oldest = next(iter(self._data))
                del self._data[oldest]
                self._days.pop(oldest, None)

    def _refresh(
        self, session: Any, dag_ids: Sequence[str], since: datetime
    ) -> dict[str, tuple[int, int]]:
        """Count again only the days whose runs changed since the last count.

        A finished run's task instances change only when it is cleared, and then it ends
        again later: it leaves its day. So a day with as many runs as before, the first
        and last ending when they did, still has the counts it had. Reading that from
        ``dag_run`` is cheap, and usually only today and the window's oldest day changed.
        """
        from airflow.models.dagrun import DagRun
        from sqlalchemy import and_, func, or_, select

        day = func.date(DagRun.end_date)
        in_window = [DagRun.state.in_(FINISHED), DagRun.end_date >= since]
        seen: dict[str, dict[str, tuple[Any, ...]]] = {dag_id: {} for dag_id in dag_ids}
        for dag_id, on, *runs in session.execute(
            select(
                DagRun.dag_id,
                day,
                func.count(),
                func.min(DagRun.end_date),
                func.max(DagRun.end_date),
            )
            .where(DagRun.dag_id.in_(list(dag_ids)), *in_window)
            .group_by(DagRun.dag_id, day)
        ).all():
            seen[dag_id][str(on)] = tuple(runs)

        kept: dict[str, dict[str, _Day]] = {}
        new: list[str] = []  # DAGs never counted: their whole window
        changed: dict[str, list[str]] = defaultdict(list)  # day -> the other DAGs to count
        for dag_id, days in seen.items():
            before = self._days.get(dag_id, {})
            kept[dag_id] = {
                d: before[d] for d, r in days.items() if d in before and before[d][0] == r
            }
            if days and not kept[dag_id]:
                new.append(dag_id)
                continue
            for d in days.keys() - kept[dag_id].keys():
                changed[d].append(dag_id)
        parts = [DagRun.dag_id.in_(new)] if new else []
        for d, ids in changed.items():
            first = min(seen[dag_id][d][1] for dag_id in ids)
            last = max(seen[dag_id][d][2] for dag_id in ids)
            parts.append(and_(DagRun.dag_id.in_(ids), DagRun.end_date.between(first, last)))
        counted = self._count_where(session, [*in_window, or_(*parts)], day) if parts else {}
        for dag_id, days in seen.items():
            for d, r in days.items():
                if d not in kept[dag_id]:
                    kept[dag_id][d] = (r, counted.get((dag_id, d), (0, 0)))
        self._days.update(kept)
        return {
            dag_id: (sum(c[0] for _, c in days.values()), sum(c[1] for _, c in days.values()))
            for dag_id, days in kept.items()
        }

    def _count(
        self, session: Any, dag_ids: Sequence[str], since: datetime
    ) -> dict[str, tuple[int, int]]:
        from airflow.models.dagrun import DagRun

        where = [
            DagRun.dag_id.in_(list(dag_ids)),
            DagRun.state.in_(FINISHED),
            DagRun.end_date >= since,
        ]
        counted = self._count_where(session, where)
        return {dag_id: counted.get((dag_id,), (0, 0)) for dag_id in dag_ids}

    @staticmethod
    def _count_where(session: Any, where: list[Any], *by: Any) -> dict[tuple, tuple[int, int]]:
        """(dag_id, each of ``by``) -> (finished, retried) task instances of the runs."""
        from airflow.models.dagrun import DagRun
        from airflow.models.taskinstance import TaskInstance as ti
        from sqlalchemy import and_, case, func, select

        live = [ti.state.in_(FINISHED)]
        if hasattr(ti, "working_set"):  # 3.4: only the live try of each instance
            live.append(ti.working_set.is_(True))
        rows = session.execute(
            select(
                DagRun.dag_id, *by, func.count(), func.sum(case((ti.try_number > 1, 1), else_=0))
            )
            .select_from(DagRun)
            .join(ti, and_(ti.dag_id == DagRun.dag_id, ti.run_id == DagRun.run_id))
            .where(*where, *live)
            .group_by(DagRun.dag_id, *by)
        ).all()
        return {tuple(map(str, key)): (int(n or 0), int(r or 0)) for *key, n, r in rows}


_task_counts = TaskCounts()


def read_totals(
    session: Any, dag_id: str, now: datetime, quiet_days: int, cache_seconds: float = 0
) -> WindowTotals:
    """Every finished run of a DAG's window, counted in SQL (read-only, four queries
    whatever the number of runs): run counts, task counts (up to ``cache_seconds``
    old), and the newest success and failure. For a DAG with more runs than the records
    hold (MAX_RUNS)."""
    from airflow.models.dagrun import DagRun
    from sqlalchemy import and_, case, func, select

    since = now - timedelta(days=WINDOW_DAYS)
    quiet_since = now - timedelta(days=quiet_days)
    run_after = getattr(DagRun, "run_after", None) or DagRun.logical_date
    in_window = [DagRun.dag_id == dag_id, DagRun.state.in_(FINISHED), DagRun.end_date >= since]
    ok, bad = DagRun.state == "success", DagRun.state == "failed"
    n, succeeded, failed, recent, first_after = session.execute(
        select(
            func.count(),
            func.sum(case((ok, 1), else_=0)),
            func.sum(case((bad, 1), else_=0)),
            func.sum(case((and_(bad, DagRun.end_date >= quiet_since), 1), else_=0)),
            func.min(run_after),
        ).where(*in_window)
    ).one()
    tasks, retried = _task_counts.get(session, [dag_id], since, cache_seconds)[dag_id]

    def newest(state: Any) -> Run | None:
        row = session.execute(
            select(DagRun.run_id, DagRun.state, DagRun.start_date, DagRun.end_date)
            .where(*in_window, state)
            .order_by(DagRun.end_date.desc())
            .limit(1)
        ).first()
        if row is None:
            return None
        return Run(run_id=row[0], state=_state(row[1]) or "", start=row[2], end=row[3])

    return WindowTotals(
        runs=int(n or 0),
        succeeded=int(succeeded or 0),
        failed=int(failed or 0),
        tasks_finished=tasks,
        tasks_retried=retried,
        quiet_days=quiet_days,
        failed_recently=int(recent or 0),
        last_success=newest(ok),
        last_failure=newest(bad),
        first_run_after=first_after,
    )


# --- The fleet page (#176) ------------------------------------------------------------
#
# Where is the platform bleeding? Every DAG's reliability level and time lost, in a
# fixed number of queries whatever the number of DAGs (never the per-DAG reads in a
# loop): the level from counts over the window's runs, with the DAG tab's own rules
# (``decide_level``); time lost with the DAG tab's own ``time_lost``, from each DAG's
# newest FLEET_DETAIL_RUNS runs instead of DETAIL_RUNS, scaled to the window.

FLEET_DETAIL_RUNS = 10  # newest runs per DAG whose tries the fleet page reads
FLEET_RUN_BATCH = 500  # runs looked up per tries query (two bind parameters each)


@dataclass(frozen=True)
class VersionFacts:
    """What the fleet page needs from a DAG version's serialized DAG: its task graph
    (for the critical path) and its schedule (for stale data). A version's facts never
    change, so the api-server keeps them with that version's score."""

    graph: Graph
    interval: float | None  # expected seconds between runs; None without a schedule
    start_date: datetime | None
    end_date: datetime | None


def version_facts(data: Any, now: datetime | None = None) -> VersionFacts:
    """A serialized DAG's facts (the plain dict the api-server stores; no DAG code runs)."""
    from dagwick.freshness import _timestamp, expected_interval, read_schedule

    dag = data.get("dag") if isinstance(data, dict) else None
    dag = dag if isinstance(dag, dict) else {}
    schedule = read_schedule(dag.get("timetable"))
    interval = None
    if not isinstance(schedule, str):
        interval = expected_interval(schedule, now or datetime.now(timezone.utc)) or None
    return VersionFacts(
        task_graph(data),
        interval,
        _timestamp(dag.get("start_date")),
        _timestamp(dag.get("end_date")),
    )


def _fleet_time_lost(
    runs: Sequence[Run], tries: Sequence[Try], window_runs: int, facts: VersionFacts | None
) -> dict[str, Any] | None:
    """``time_lost`` of one DAG's newest runs, scaled to its window; None without a
    task graph to find the critical path in."""
    if facts is None or not facts.graph.upstream:
        return None
    lost = time_lost(runs, tries, run_paths(runs, tries, facts.graph), window_runs)
    keys = ("seconds", "estimated", "runs", "window_runs", "share_pct", "breakdown", "reason")
    return {key: lost[key] for key in keys}


def fleet_reliability(
    dag_ids: Sequence[str],
    facts: Mapping[str, VersionFacts | None],
    now: datetime | None = None,
    settings: Mapping[str, Any] | None = None,
    cache_seconds: float = 0,
) -> dict[str, dict[str, Any]]:
    """dag_id -> its reliability level and time lost, for the fleet page (#176).

    Read-only, and never a query per DAG: the window's run counts per DAG (every
    finished run of the window, as on the DAG tab), the task counts of those runs (only
    for the DAGs whose level depends on the retry rate), the newest FLEET_DETAIL_RUNS
    runs of each DAG, their tries, and their earlier tries where this Airflow keeps them
    apart (3.1-3.3). That is at most five queries, plus one or two for each further
    FLEET_RUN_BATCH runs whose tries are read. The task counts may be up to
    ``cache_seconds`` old (``TaskCounts``). ``facts`` are each
    DAG's latest ``VersionFacts`` (None when unknown: then it is never stale and its
    time lost is None). The level is the DAG tab's; time lost is the DAG tab's measure
    from fewer runs, so it is estimated whenever a DAG ran more than that.
    """
    from airflow.models.dagrun import DagRun
    from airflow.models.taskinstance import TaskInstance
    from airflow.utils.session import create_session
    from sqlalchemy import and_, case, func, select, tuple_

    from dagwick.freshness import is_stale

    try:
        from airflow.models.taskinstancehistory import TaskInstanceHistory
    except ImportError:  # Airflow 3.4: earlier tries are archived task_instance rows
        TaskInstanceHistory = None
    try:
        from airflow.models.taskreschedule import TaskReschedule
    except ImportError:
        TaskReschedule = None

    if not dag_ids:
        return {}
    now = now or datetime.now(timezone.utc)
    th = _thresholds(settings)
    since = now - timedelta(days=WINDOW_DAYS)
    quiet_since = now - timedelta(days=int(th["quiet_days"]))
    run_after = getattr(DagRun, "run_after", None) or DagRun.logical_date
    ranked = (
        select(
            DagRun.dag_id.label("dag_id"),
            DagRun.run_id.label("run_id"),
            DagRun.state.label("state"),
            DagRun.start_date.label("start_date"),
            DagRun.end_date.label("end_date"),
            run_after.label("run_after"),
            func.row_number()
            .over(partition_by=DagRun.dag_id, order_by=DagRun.end_date.desc())
            .label("n"),
        )
        .where(
            DagRun.dag_id.in_(list(dag_ids)),
            DagRun.state.in_(FINISHED),
            DagRun.end_date >= since,
        )
        .subquery()
    )
    r = ranked.c
    ok, bad = r.state == "success", r.state == "failed"
    ti = TaskInstance

    def level_counts(dag_id: str) -> LevelCounts:
        """The DAG's counts, without its tasks."""
        finished, succeeded, recent, last_ok, last_bad, first_run = counts.get(
            dag_id, (0, 0, 0, None, None, None)
        )
        known = facts.get(dag_id)
        stale = bool(finished) and bool(known and known.interval)
        if stale:
            stale = is_stale(
                known.interval,
                now=now,
                last_success=last_ok,
                first_run=first_run,
                start_date=known.start_date,
                end_date=known.end_date,
            )
        return LevelCounts(
            finished=int(finished or 0),
            succeeded=int(succeeded or 0),
            last_failed=last_bad is not None and (last_ok is None or _ts(last_bad) > _ts(last_ok)),
            recent_failures=int(recent or 0),
            stale=stale,
            last_success=last_ok,
            interval=known.interval if known else None,
        )

    with create_session() as session:
        counts = {
            dag_id: row
            for dag_id, *row in session.execute(
                select(
                    r.dag_id,
                    func.count(),
                    func.sum(case((ok, 1), else_=0)),
                    func.sum(case((and_(bad, r.end_date >= quiet_since), 1), else_=0)),
                    func.max(case((ok, r.end_date))),
                    func.max(case((bad, r.end_date))),
                    func.min(r.run_after),
                ).group_by(r.dag_id)
            ).all()
        }
        levels = {dag_id: level_counts(dag_id) for dag_id in dag_ids}
        # The task counts are the expensive read (every task instance of the window), and
        # the retry rate only tells Reliable from At risk: skip the DAGs that are neither.
        undecided = [
            dag_id
            for dag_id, found in levels.items()
            if decide_level(found, now, settings)["level"] in ("reliable", "at_risk")
        ]
        found_tasks = _task_counts.get(session, undecided, since, cache_seconds)
        for dag_id, (n, retried) in found_tasks.items():
            levels[dag_id] = replace(levels[dag_id], tasks_finished=n, tasks_retried=retried)
        runs: dict[str, list[Run]] = defaultdict(list)
        for dag_id, run_id, state, start, end in session.execute(
            select(r.dag_id, r.run_id, r.state, r.start_date, r.end_date).where(
                r.n <= FLEET_DETAIL_RUNS
            )
        ).all():
            runs[dag_id].append(Run(run_id=run_id, state=_state(state) or "", start=start, end=end))
        tries: dict[str, list[Try]] = defaultdict(list)
        if runs:
            extra: list[Any] = []
            if TaskReschedule is not None and hasattr(TaskReschedule, "ti_id"):
                pokes = select(TaskReschedule.ti_id).where(TaskReschedule.ti_id == ti.id)
                extra = [
                    pokes.exists().correlate(ti),
                    select(func.min(TaskReschedule.start_date))
                    .where(TaskReschedule.ti_id == ti.id)
                    .correlate(ti)
                    .scalar_subquery(),
                ]
            # By the runs' own keys: joined to ``ranked``, Postgres can misjudge how few
            # runs match and scan all of task_instance.
            keys = [(dag_id, run.run_id) for dag_id, found in runs.items() for run in found]
            for i in range(0, len(keys), FLEET_RUN_BATCH):
                batch = keys[i : i + FLEET_RUN_BATCH]
                for row in session.execute(
                    select(ti.dag_id, *_try_columns(ti), *extra)
                    .where(tuple_(ti.dag_id, ti.run_id).in_(batch))
                    # 3.4 hides archived (earlier) tries from ORM queries unless asked.
                    .execution_options(include_all_attempts=True)
                ).all():
                    rescheduled = bool(row[14]) if len(row) > 14 else False
                    first_poke = row[15] if len(row) > 15 else None
                    tries[row[0]].append(_try(row[1:], rescheduled, first_poke))
                if TaskInstanceHistory is not None:
                    tih = TaskInstanceHistory
                    for row in session.execute(
                        select(tih.dag_id, *_try_columns(tih)).where(
                            tuple_(tih.dag_id, tih.run_id).in_(batch)
                        )
                    ).all():
                        tries[row[0]].append(_try(row[1:]))

    result = {}
    for dag_id in dag_ids:
        finished = levels[dag_id].finished
        level = decide_level(levels[dag_id], now, settings)
        result[dag_id] = {
            "level": level["level"],
            "label": level["label"],
            "reasons": level["reasons"],
            "runs": finished,
            "time_lost": _fleet_time_lost(
                runs.get(dag_id, []), tries.get(dag_id, []), finished, facts.get(dag_id)
            ),
        }
    return result
