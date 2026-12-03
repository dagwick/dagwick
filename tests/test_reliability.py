"""Time lost to retries and waiting (#168): ``dagwick.reliability``.

The timelines below are seconds after T0: ``ran("load", 0, 40, 43, 60)`` was ready at
0 s, queued at 40 s, started at 43 s and ended at 60 s. ``golden/reliability_probe.json``
holds real rows from Airflow 3.4.0 for the same cases.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import DagSerialization

from dagwick.reliability import (
    WAITS_LONGER_MIN_SECONDS,
    Limits,
    Run,
    Try,
    chains,
    concurrency_limits,
    deferred,
    instance_loss,
    pool_slots,
    retry_overhead,
    run_time_lost,
    time_lost,
    waiting,
)

HERE = Path(__file__).parent
T0 = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)


def at(seconds):
    return None if seconds is None else T0 + timedelta(seconds=seconds)


def ran(task_id, scheduled, queued, start, end, *, run="r1", n=1, state="success", **kw):
    """One try: ready, queued, started and ended at these seconds (None: not recorded)."""
    return Try(
        run_id=run,
        task_id=task_id,
        try_number=n,
        state=state,
        scheduled=at(scheduled),
        queued=at(queued),
        start=at(start),
        end=at(end),
        **kw,
    )


def busy(task_id, start, end, **kw):
    """A try that held a slot from ``start`` to ``end``, with no wait of its own."""
    return ran(task_id, start, start, start, end, **kw)


def a_run(run_id="r1", start=0, end=600, state="success"):
    return Run(run_id, state, at(start), at(end))


@pytest.fixture(scope="module")
def schema():
    import jsonschema  # installed with Airflow in the dev environment

    document = json.loads((HERE / "schemas" / "reliability.json").read_text(encoding="utf-8"))
    validator = jsonschema.validators.validator_for(document)
    validator.check_schema(document)
    return validator(document)


# --- one try: how long it waited -------------------------------------------------


def test_waiting_splits_the_scheduler_from_the_worker():
    # Pools and concurrency limits hold a try before it is queued; then a worker picks it up.
    wait = waiting(ran("load", 0, 40, 43, 60))
    assert (wait.scheduling, wait.queue, wait.total) == (40.0, 3.0, 43.0)


def test_waiting_is_unknown_without_a_queue_time():
    assert waiting(ran("load", 0, None, 3, 60)) is None
    assert waiting(ran("load", 0, 1, None, None)) is None  # it never started


def test_naive_timestamps_from_sqlite_are_utc():
    aware = ran("load", 0, 40, 43, 60)
    start, end, queued, scheduled = (at(s).replace(tzinfo=None) for s in (43, 60, 40, 0))
    naive = Try("r1", "load", 1, "success", start, end, queued, scheduled)
    assert waiting(naive) == waiting(aware)


def test_without_scheduled_dttm_only_the_queue_wait_counts():
    wait = waiting(ran("load", None, 40, 43, 60))
    assert (wait.scheduling, wait.total) == (None, 3.0)


def test_a_deferred_try_has_no_waiting():
    # As Airflow 3.4 records it: the try started at 9.9 s and deferred. Its trigger fired
    # at 21.2 s, which set scheduled and queued again; the start stayed.
    nap = ran("nap", 21.2, 21.24, 9.9, 23.6)
    assert deferred(nap)
    assert waiting(nap) is None


def test_clock_skew_is_not_a_deferral():
    skewed = ran("load", 0, 10.5, 10.0, 20)  # queued half a second "after" it started
    assert not deferred(skewed)
    assert waiting(skewed).queue == 0.0


def test_a_sensor_in_reschedule_mode_has_no_waiting():
    # Its row holds only the last poke; the gaps between pokes are by design.
    assert waiting(ran("wait_for_file", 0, 1, 2, 3, rescheduled=True)) is None


# --- one task instance: what retrying cost ------------------------------------------


def test_no_retries_cost_nothing():
    assert retry_overhead([ran("load", 0, 1, 2, 9)]) == 0.0
    unstarted = ran("load", 0, None, None, None, state="failed")
    assert retry_overhead([unstarted, ran("load", 10, 11, 12, 15, n=2)]) == 0.0


def test_retry_overhead_is_the_failed_try_and_the_retry_delay():
    failed = ran("load", 0, 1, 2, 6, state="failed")  # ran 4 s and failed
    retry = ran("load", 11, 12, 14, 20, n=2)  # ready after retry_delay=5s, then waited 3 s
    assert retry_overhead([failed, retry]) == 9.0  # 4 s of failed run + 5 s retry_delay
    loss = instance_loss([failed, retry])
    assert (loss.scheduling, loss.queue, loss.retries) == (2.0, 3.0, 9.0)
    assert loss.total == 14.0  # final start - first scheduled: the retry's wait counts once


def test_a_deferred_try_that_failed_costs_its_retry_but_not_its_time_on_the_trigger():
    # Airflow 3.4's rows: try 1 started at 11.053 s and deferred; its trigger fired at
    # 22.2 s and it failed at 24.621 s. Try 2 started at 28.329 s (retry_delay=3s).
    first = ran("nap", 22.2, 22.269, 11.053, 24.621, state="failed", max_tries=1)
    second = ran("nap", 39.242, 39.263, 28.329, 41.479, n=2, max_tries=1)
    assert retry_overhead([first, second]) == pytest.approx(28.329 - 11.053 - (22.2 - 11.053))


# --- which tries count ----------------------------------------------------------------


def test_tries_that_never_ran_are_left_out():
    tries = [
        ran("a", 0, 1, 2, 3, state="skipped"),
        ran("b", None, None, None, None, state="upstream_failed"),
        ran("c", 0, 1, 2, 3),
    ]
    assert list(chains(tries, [a_run()])) == [("r1", "c", -1)]


@pytest.mark.parametrize("finished_first", [True, False])
def test_a_try_read_from_both_tables_counts_once(finished_first):
    failed = ran("load", 0, 1, 2, 5, state="failed")
    unfinished_copy = ran("load", 0, 1, 2, None, state="up_for_retry")
    copies = [failed, unfinished_copy] if finished_first else [unfinished_copy, failed]
    final = ran("load", 10, 10, 11, 15, n=2)
    chain = chains([*copies, final], [a_run()])[("r1", "load", -1)]
    assert [(t.try_number, t.end) for t in chain] == [(1, at(5)), (2, at(15))]


def test_a_manual_clear_is_not_a_retry():
    # retries=1, so max_tries=1. A user cleared the failed task the next day, and
    # Airflow raised max_tries to 2 + 1 for the new try.
    day = 86400
    tries = [
        ran("load", 0, 1, 2, 5, state="failed", max_tries=1),
        ran("load", 10, 11, 12, 15, n=2, state="failed", max_tries=1),
        ran("load", day, day + 1, day + 2, day + 9, n=3, max_tries=3),
    ]
    (chain,) = chains(tries, [a_run(end=day + 10)]).values()
    assert [t.try_number for t in chain] == [3]
    assert retry_overhead(chain) == 0.0


def test_tries_from_before_the_run_was_cleared_are_left_out():
    # Clearing a finished run resets its start; the tries of its first go stay in the
    # history, but aren't part of the run that finished.
    tries = [ran("load", 0, 1, 2, 5, state="failed"), ran("load", 500, 501, 502, 510, n=2)]
    (chain,) = chains(tries, [a_run(start=499, end=520)]).values()
    assert [t.try_number for t in chain] == [2]


def test_tries_of_runs_not_read_are_ignored():
    assert chains([ran("load", 0, 1, 2, 5, run="elsewhere")], [a_run()]) == {}


# --- the section: time lost on the critical path ----------------------------------


def test_waiting_off_the_critical_path_is_not_time_lost():
    tries = [
        ran("extract", 0, 0, 0, 10),
        ran("enrich", 10, 70, 70, 80),  # waited a minute, in a parallel branch
        ran("transform", 10, 10, 10, 200),
        ran("load", 200, 230, 230, 240),  # waited 30 s, on the critical path
    ]
    lost = time_lost([a_run(end=240)], tries, {"r1": ["extract", "transform", "load"]})
    assert lost["seconds"] == 30.0
    assert lost["breakdown"] == {"retries": 0.0, "queue": 0.0, "scheduling": 30.0}
    assert [t["task_id"] for t in lost["top_tasks"]] == ["load"]
    assert lost["share_pct"] == 12.5
    assert lost["estimated"] is False and lost["reason"] is None


def test_retries_on_the_critical_path_are_time_lost():
    tries = [
        ran("fetch", 0, 0, 0, 30, state="failed"),
        ran("fetch", 90, 90, 90, 100, n=2),  # retry_delay=60s
        ran("load", 100, 100, 100, 110),
    ]
    lost = time_lost([a_run(end=110)], tries, {"r1": ["fetch", "load"]})
    assert lost["breakdown"] == {"retries": 90.0, "queue": 0.0, "scheduling": 0.0}
    assert lost["top_tasks"][0] == {
        "task_id": "fetch",
        "seconds": 90.0,
        "retries": 90.0,
        "queue": 0.0,
        "scheduling": 0.0,
        "runs": 1,
        "cause": None,
    }
    assert run_time_lost(chains(tries, [a_run()]), ["fetch", "load"])["fetch"].retries == 90.0


def test_a_mapped_task_counts_the_instance_that_finished_last():
    # Five map indexes and one pool slot: index 4 waited 40 s and finished last. The
    # run lost those 40 s, not the 0 + 10 + 20 + 30 + 40 s the indexes waited in all.
    tries = [
        ran("split", 0, 10 * i, 10 * i, 10 * i + 10, map_index=i, pool="api") for i in range(5)
    ]
    lost = time_lost([a_run(end=50)], tries, {"r1": ["split"]}, pools={"api": 1})
    assert lost["seconds"] == 40.0
    assert lost["cause"]["text"] == "waited in pool `api` (1 slot)"


def test_deferred_tries_and_rescheduled_sensors_are_left_out():
    tries = [
        ran("wait_for_file", 0, 1, 2, 3, rescheduled=True),
        ran("nap", 21.2, 21.24, 9.9, 23.6),
    ]
    lost = time_lost([a_run()], tries, {"r1": ["wait_for_file", "nap"]})
    assert lost["seconds"] == 0.0
    assert lost["rescheduled_sensors"] == [{"task_id": "wait_for_file", "runs": 1}]
    assert lost["left_out"] == {"deferred": 1, "no_queue_time": 0}


def test_a_try_without_a_queue_time_is_left_out_of_the_waiting():
    tries = [
        ran("extract", 0, 5, 5, 10),
        ran("load", 10, None, 20, 30),  # its 10 s wait is unknown
        ran("report", 30, 30, 30, 40),
    ]
    lost = time_lost([a_run()], tries, {"r1": ["extract", "load", "report"]})
    assert lost["seconds"] == 5.0
    assert lost["left_out"] == {"deferred": 0, "no_queue_time": 1}
    assert lost["reason"] is None


def test_mostly_missing_queue_times_report_retries_only():
    tries = [
        ran("extract", 0, None, 5, 10),
        ran("load", 10, None, 12, 15, state="failed"),
        ran("load", 20, None, 21, 30, n=2),
        ran("report", 30, 31, 31, 40),
    ]
    lost = time_lost([a_run()], tries, {"r1": ["extract", "load", "report"]})
    assert lost["reason"] == "no_queue_times"
    assert lost["breakdown"] == {"retries": 9.0, "queue": None, "scheduling": None}
    assert lost["seconds"] == 9.0
    assert lost["cause"] is None and lost["waits_longer_than_runs"] == []


def test_tasks_the_scheduler_finishes_itself_dont_count_as_missing_queue_times():
    # An EmptyOperator never reaches a worker: no queue time, and start == end.
    markers = [ran(f"marker_{i}", None, None, 10, 10) for i in range(5)]
    tries = [*markers, ran("load", 0, 30, 30, 40)]
    lost = time_lost([a_run()], tries, {"r1": ["marker_0", "load"]})
    assert lost["reason"] is None
    assert lost["seconds"] == 30.0
    assert lost["left_out"] == {"deferred": 0, "no_queue_time": 0}


def test_the_window_total_is_scaled_from_the_runs_with_detail():
    runs = [a_run(f"r{i}") for i in range(4)]
    tries = [ran("load", 0, 10, 10, 20, run=r.run_id) for r in runs]
    paths = {r.run_id: ["load"] for r in runs}
    lost = time_lost(runs, tries, paths, window_runs=100)
    assert (lost["estimated"], lost["runs"], lost["window_runs"]) == (True, 4, 100)
    assert lost["seconds"] == 1000.0  # 10 s a run, over 100 runs
    assert lost["top_tasks"][0]["seconds"] == 1000.0
    exact = time_lost(runs, tries, paths, window_runs=4)
    assert (exact["estimated"], exact["seconds"]) == (False, 40.0)


@pytest.mark.parametrize(
    ("runs", "paths", "reason"),
    [([], {}, "no_runs"), ([a_run()], {}, "no_critical_path")],
)
def test_nothing_to_measure_says_why(runs, paths, reason, schema):
    lost = time_lost(runs, [ran("load", 0, 1, 2, 3)], paths)
    assert lost["reason"] == reason
    assert lost["seconds"] is None and lost["breakdown"] is None
    schema.validate({"time_lost": lost})


def test_top_tasks_are_the_three_that_lost_the_most():
    tries, t = [], 0
    for task_id, wait in {"a": 5, "b": 50, "c": 20, "d": 0, "e": 10}.items():
        tries.append(ran(task_id, t, t + wait, t + wait, t + wait + 1))
        t += wait + 1
    lost = time_lost([a_run(end=t)], tries, {"r1": ["a", "b", "c", "d", "e"]})
    top = [(task["task_id"], task["seconds"]) for task in lost["top_tasks"]]
    assert top == [("b", 50.0), ("c", 20.0), ("e", 10.0)]
    assert lost["seconds"] == 85.0


# --- why tasks waited -------------------------------------------------------------------


def test_the_cause_is_a_pool_this_dags_tasks_filled():
    tries = [
        busy("a", 0, 60, pool="etl_pool"),
        busy("b", 0, 60, pool="etl_pool"),
        ran("load", 0, 60, 60, 70, pool="etl_pool"),
    ]
    lost = time_lost([a_run()], tries, {"r1": ["load"]}, pools={"etl_pool": 2})
    assert lost["cause"] == {
        "kind": "pool",
        "pool": "etl_pool",
        "slots": 2,
        "text": "waited in pool `etl_pool` (2 slots)",
        "share_pct": 100.0,
    }
    assert lost["top_tasks"][0]["cause"] == lost["cause"]


@pytest.mark.parametrize(("held", "kind"), [(3, "pool"), (2, "worker")])
def test_a_pool_counts_slots_not_tasks(held, kind):
    # A default_pool cut to 4 slots, and a task that needs 2: one holding 3 leaves too
    # few, one holding 2 doesn't. (The default pool is only named when it was full.)
    tries = [
        busy("a", 0, 60, pool="default_pool", pool_slots=held),
        ran("load", 0, 60, 60, 70, pool="default_pool", pool_slots=2),
    ]
    lost = time_lost([a_run()], tries, {"r1": ["load"]}, pools={"default_pool": 4})
    assert lost["cause"]["kind"] == kind


LOAD_WAITS = ran("load", 0, 60, 60, 70, map_index=1)


@pytest.mark.parametrize(
    ("others", "limits", "text"),
    [
        (
            [busy("a", 0, 60), busy("b", 0, 60)],
            Limits(max_active_tasks=2),
            "limited by `max_active_tasks=2`",
        ),
        (
            [busy("load", 0, 60, run="r0")],  # the same task, in an earlier run
            Limits(max_active_tis_per_dag={"load": 1}),
            "limited by `max_active_tis_per_dag=1`",
        ),
        (
            [busy("load", 0, 60, map_index=0)],  # another map index of the same run
            Limits(max_active_tis_per_dagrun={"load": 1}),
            "limited by `max_active_tis_per_dagrun=1`",
        ),
    ],
)
def test_the_cause_is_a_concurrency_limit_the_dag_reached(others, limits, text):
    lost = time_lost([a_run()], [*others, LOAD_WAITS], {"r1": ["load"]}, limits=limits)
    assert lost["cause"]["kind"] == "limit"
    assert lost["cause"]["text"] == text


def test_a_limit_the_dag_didnt_reach_is_not_the_cause():
    # One task instance ran beside it: a limit of 2 wasn't reached, even though that
    # task took two pool slots (limits count task instances, not slots).
    tries = [busy("a", 0, 60, pool_slots=2), LOAD_WAITS]
    lost = time_lost([a_run()], tries, {"r1": ["load"]}, limits=Limits(max_active_tasks=2))
    assert lost["cause"]["kind"] == "worker"


def test_a_pool_of_its_own_is_named_even_when_other_dags_fill_it():
    # Other DAGs' tries aren't read, but a pool the DAG chose is the likely cause.
    tries = [ran("load", 0, 60, 60, 70, pool="etl_pool")]
    lost = time_lost([a_run()], tries, {"r1": ["load"]}, pools={"etl_pool": 4})
    assert lost["cause"]["text"] == "waited in pool `etl_pool` (4 slots)"


@pytest.mark.parametrize(
    ("pool", "pools"),
    [("default_pool", {"default_pool": 128}), ("etl_pool", {"etl_pool": -1})],
)
def test_the_default_pool_or_an_unlimited_pool_is_never_blamed_alone(pool, pools):
    tries = [ran("load", 0, 60, 60, 70, pool=pool)]
    lost = time_lost([a_run()], tries, {"r1": ["load"]}, pools=pools)
    assert lost["cause"] == {"kind": "worker", "text": "waiting for a worker", "share_pct": 100.0}


def test_waiting_after_the_task_was_queued_is_waiting_for_a_worker():
    tries = [ran("load", 0, 10, 50, 60, pool="etl_pool")]
    lost = time_lost([a_run()], tries, {"r1": ["load"]}, pools={"etl_pool": 4})
    assert lost["cause"]["kind"] == "worker"
    assert lost["cause"]["share_pct"] == 80.0


def test_no_cause_for_less_than_a_second_of_waiting():
    lost = time_lost([a_run()], [ran("load", 0, 0.4, 0.5, 10)], {"r1": ["load"]})
    assert lost["seconds"] == 0.5
    assert lost["cause"] is None


# --- "waits longer than it runs" --------------------------------------------------------


@pytest.mark.parametrize(
    ("wait", "run_time", "flagged"),
    [
        (45, 10, True),
        (WAITS_LONGER_MIN_SECONDS, 10, True),  # exactly half a minute counts
        (29, 10, False),  # less than half a minute is noise
        (60, 60, False),  # as long as it runs isn't longer
    ],
)
def test_waits_longer_than_it_runs(wait, run_time, flagged):
    runs = [a_run(f"r{i}") for i in range(3)]
    tries = [ran("load", 0, wait, wait, wait + run_time, run=r.run_id) for r in runs]
    lost = time_lost(runs, tries, {r.run_id: ["load"] for r in runs})
    expected = {
        "task_id": "load",
        "median_wait_seconds": float(wait),
        "median_run_seconds": float(run_time),
        "tries": 3,
    }
    assert lost["waits_longer_than_runs"] == ([expected] if flagged else [])


def test_waits_longer_than_it_runs_looks_off_the_critical_path_too():
    tries = [ran("enrich", 0, 60, 60, 70), ran("load", 0, 0, 0, 100)]
    lost = time_lost([a_run()], tries, {"r1": ["load"]})
    assert lost["seconds"] == 0.0
    assert [f["task_id"] for f in lost["waits_longer_than_runs"]] == ["enrich"]


# --- reading the limits and the pools ---------------------------------------------------


def test_concurrency_limits_come_from_the_serialized_dag():
    from airflow.providers.standard.operators.empty import EmptyOperator
    from airflow.sdk import DAG, task

    with DAG("limits", schedule=None, max_active_tasks=4) as dag:
        EmptyOperator(task_id="load", max_active_tis_per_dag=2)

        @task(max_active_tis_per_dagrun=1)
        def split(x):
            return x

        split.expand(x=[1, 2])  # a mapped task keeps its limits in partial_kwargs

    data = DagSerialization.to_dict(dag)  # what the api-server stores
    assert concurrency_limits(data) == Limits(4, {"load": 2}, {"split": 1})


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"dag": None},
        {"dag": {"max_active_tasks": True, "tasks": [None, {"__var": {"task_id": 3}}]}},
        {"dag": {"tasks": [{"task_id": "x", "max_active_tis_per_dag": "2"}]}},
    ],
)
def test_concurrency_limits_ignore_what_they_cannot_read(data):
    assert concurrency_limits(data) == Limits()


def test_pool_slots_reads_the_pool_table(airflow_db):
    from airflow.models.pool import Pool
    from sqlalchemy import insert

    with airflow_db.begin() as conn:
        conn.execute(
            insert(Pool.__table__),
            [
                {"pool": "etl_pool", "slots": 4, "description": "", "include_deferred": False},
                {"pool": "open", "slots": -1, "description": "", "include_deferred": False},
                {"pool": "other", "slots": 9, "description": "", "include_deferred": False},
            ],
        )
    assert pool_slots(["etl_pool", "open", "gone", ""]) == {"etl_pool": 4, "open": -1}
    assert pool_slots([]) == {}


# --- real runs and the response schema --------------------------------------------------


def _probe(dag_id):
    """time_lost on real rows Airflow 3.4.0 wrote (see the file's "about")."""
    probe = json.loads((HERE / "golden" / "reliability_probe.json").read_text(encoding="utf-8"))
    dag = probe["dags"][dag_id]

    def when(value):
        return None if value is None else datetime.fromisoformat(value)

    runs = [Run(r["run_id"], r["state"], when(r["start"]), when(r["end"])) for r in dag["runs"]]
    times = ("scheduled", "queued", "start", "end")
    tries = [Try(**{**t, **{k: when(t[k]) for k in times}}) for t in dag["tries"]]
    limits = Limits(**dag["limits"])
    return time_lost(runs, tries, dag["paths"], limits=limits, pools=probe["pools"])


def test_real_runs_a_one_slot_pool_is_waiting_before_the_task_is_queued(schema):
    # #168 expected a 1-slot pool to show as queue wait (start - queued). The scheduler
    # holds the task *before* queueing it, so it shows as scheduling (queued - scheduled).
    lost = _probe("probe_168_chain")
    schema.validate({"time_lost": lost})
    pooled, load = lost["top_tasks"]
    assert pooled["task_id"] == "pooled_2"
    assert (pooled["scheduling"], pooled["queue"]) == (39.0, 0.0)
    assert pooled["cause"]["text"] == "waited in pool `probe_pool` (1 slot)"
    assert (load["task_id"], load["retries"]) == ("load", 16.1)  # 2 x (3.2 s failed + 4 s delay)
    assert lost["seconds"] == 55.1  # side_long, the longest task, is off the path


def test_real_runs_deferred_retried_and_rescheduled_tasks(schema):
    lost = _probe("probe_168")
    schema.validate({"time_lost": lost})
    by_task = {t["task_id"]: t for t in lost["top_tasks"]}
    assert by_task["pooled_c"]["scheduling"] == 35.1
    assert by_task["deferred_flaky"]["retries"] == 6.1  # without its 11 s on the trigger
    assert lost["left_out"] == {"deferred": 2, "no_queue_time": 0}
    assert lost["rescheduled_sensors"] == [{"task_id": "resched", "runs": 2}]


def test_real_runs_max_active_tasks(schema):
    lost = _probe("probe_168_limit")
    schema.validate({"time_lost": lost})
    assert lost["seconds"] == 12.0
    assert lost["cause"]["text"] == "limited by `max_active_tasks=2`"


def _random_runs(rng):
    runs, tries, paths = [], [], {}
    for r in range(rng.randint(0, 4)):
        run_id, base = f"r{r}", rng.uniform(0, 1000)
        runs.append(Run(run_id, rng.choice(["success", "failed"]), at(base), at(base + 900)))
        task_ids = [f"t{i}" for i in range(rng.randint(1, 5))]
        for task_id in task_ids:
            for map_index in rng.choice([[-1], [0, 1, 2]]):
                clock = base
                for n in range(1, rng.randint(1, 3) + 1):
                    scheduled = clock + rng.uniform(0, 30)
                    queued = scheduled + rng.uniform(0, 30)
                    start = queued + rng.uniform(-20, 30)  # before queued: deferred
                    end = start + rng.uniform(0, 60)

                    def maybe(value):
                        return None if rng.random() < 0.15 else value

                    tries.append(
                        ran(
                            task_id,
                            maybe(scheduled),
                            maybe(queued),
                            maybe(start),
                            maybe(end),
                            run=run_id,
                            n=n,
                            state=rng.choice(["success", "failed", "up_for_retry", "skipped"]),
                            map_index=map_index,
                            max_tries=rng.choice([None, 2, 2, 5]),
                            pool=rng.choice([None, "default_pool", "p"]),
                            pool_slots=rng.randint(1, 2),
                            rescheduled=rng.random() < 0.1,
                        )
                    )
                    clock = end + rng.uniform(0, 20)
        if rng.random() < 0.8:
            paths[run_id] = rng.sample([*task_ids, "gone"], k=rng.randint(1, len(task_ids)))
    return runs, tries, paths


def test_parts_add_up_and_nothing_is_negative_on_random_runs(schema):
    rng = random.Random(168)
    for _ in range(400):
        runs, tries, paths = _random_runs(rng)
        lost = time_lost(
            runs,
            tries,
            paths,
            window_runs=rng.choice([None, 3, 60]),
            limits=Limits(rng.choice([None, 1, 2]), {"t0": 1}, {"t1": 1}),
            pools={"p": rng.choice([1, 2, -1]), "default_pool": 128},
        )
        schema.validate({"time_lost": lost})
        if lost["seconds"] is None:
            continue
        parts = lost["breakdown"]
        added = parts["retries"] + (parts["queue"] or 0.0) + (parts["scheduling"] or 0.0)
        assert added == pytest.approx(lost["seconds"], abs=0.2)
        assert all(t["seconds"] <= lost["seconds"] + 0.1 for t in lost["top_tasks"])
