"""Run reliability (#165): the time runs lose to waiting and to retries (#168).

A run that ends green can still lose minutes a day to tasks waiting for a pool slot
or a worker, and to tries that fail and wait out their ``retry_delay``. Airflow shows
each try on its own and never adds this up. ``time_lost`` does, counting only the
critical path (#170): waiting off the path doesn't delay the run, and counting it
would add up parallel branches twice.

Everything here is a pure function over plain records (``Run``, ``Try``, ``Limits``)
with no Airflow or database imports, so each rule is tested with plain values. Only
``pool_slots`` reads the database (read-only, lazy imports). Not part of the score.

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

import statistics
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
from itertools import accumulate
from typing import Any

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
    """A finished DAG run whose tries were read."""

    run_id: str
    state: str
    start: datetime | None = None
    end: datetime | None = None


@dataclass(frozen=True)
class Try:
    """One try of one task instance: a row of ``task_instance`` or of its history."""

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
    automatic retries keep it."""
    for i in range(len(ordered) - 1, 0, -1):
        before, after = ordered[i - 1].max_tries, ordered[i].max_tries
        if before is not None and after is not None and before != after:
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

    by_run: dict[str, dict[Key, list[Try]]] = defaultdict(dict)
    for key, chain in all_chains.items():
        by_run[key[0]][key] = chain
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
