"""Reliability on the fleet page (#176): ``dagwick.reliability.fleet_reliability``.

The fleet must say what each DAG's own tab says, without reading DAG by DAG: these
tests seed Airflow's real tables (SQLite) and compare the fleet's level and time lost
with ``fetch_reliability`` for the same DAG, and count the queries.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from test_reliability_data import NOW, _count_queries, _dag_row, _seed
from test_reliability_types import TYPES, interfaces

from dagwick import reliability
from dagwick.reliability import (
    FLEET_DETAIL_RUNS,
    Graph,
    VersionFacts,
    fetch_reliability,
    fleet_reliability,
    version_facts,
)

HOURLY = {
    "__type": "airflow.timetables.trigger.CronTriggerTimetable",
    "__var": {"expression": "0 * * * *", "timezone": "UTC"},
}
MAX_QUERIES = 5  # runs, task counts, detail runs, tries, earlier tries (3.1-3.3)


def _data(dag_id: str, tasks: int = 2, timetable=None) -> dict:
    """The serialized DAG ``_seed`` stores, so the fleet gets the same facts."""
    names = [f"t{i}" for i in range(tasks)]
    dag = {
        "dag_id": dag_id,
        "tasks": [
            {"__var": {"task_id": n, "downstream_task_ids": names[i + 1 : i + 2]}}
            for i, n in enumerate(names)
        ],
    }
    if timetable:
        dag["timetable"] = timetable
    return {"dag": dag}


def _same_as_the_dag_tab(dag_id, fleet, now=NOW):
    tab = fetch_reliability(dag_id, now)
    mine = fleet[dag_id]
    assert (mine["level"], mine["label"], mine["reasons"]) == (
        tab["level"]["level"],
        tab["level"]["label"],
        tab["level"]["reasons"],
    )
    assert mine["runs"] == tab["window"]["runs"]
    return tab, mine


# --- version facts -----------------------------------------------------------------------


def test_version_facts_read_the_task_graph_and_the_schedule():
    facts = version_facts(_data("d", tasks=3, timetable=HOURLY), NOW)
    assert facts.graph.upstream == {
        "t0": frozenset(),
        "t1": frozenset({"t0"}),
        "t2": frozenset({"t1"}),
    }
    assert facts.interval == 3600


@pytest.mark.parametrize(
    "timetable",
    [None, {"__type": "airflow.timetables.simple.NullTimetable", "__var": {}}, "garbage"],
)
def test_a_dag_without_a_schedule_has_no_interval(timetable):
    data = _data("d")
    data["dag"]["timetable"] = timetable
    assert version_facts(data, NOW).interval is None


@pytest.mark.parametrize("data", [None, {}, {"dag": None}, {"dag": "x"}, []])
def test_version_facts_of_anything_else_are_empty(data):
    facts = version_facts(data, NOW)
    assert (facts.graph.upstream, facts.interval) == ({}, None)


# --- the same level as the DAG tab ---------------------------------------------------------


def test_the_fleet_says_what_each_dag_tab_says(airflow_db):
    _seed(airflow_db, "steady", runs=12, failed=())
    _seed(airflow_db, "shaky", runs=10, failed=(2,))  # 90 %: at risk, not unreliable
    _seed(airflow_db, "broken", runs=12, failed=(0,))
    _seed(airflow_db, "new", runs=3)
    ids = ["steady", "shaky", "broken", "new"]
    fleet = fleet_reliability(ids, {d: version_facts(_data(d), NOW) for d in ids}, NOW)
    levels = {d: _same_as_the_dag_tab(d, fleet)[1]["level"] for d in ids}
    # Every newest run retried a task: 2 of 24 task instances, too many for Reliable.
    assert levels == {
        "steady": "at_risk",
        "shaky": "at_risk",
        "broken": "unreliable",
        "new": "not_enough_runs",
    }
    assert {"code": "last_run_failed", "text": "The last run failed"} in fleet["broken"]["reasons"]


def test_time_lost_is_the_dag_tabs_when_every_run_is_read(airflow_db):
    _seed(airflow_db, "demo", runs=FLEET_DETAIL_RUNS)
    fleet = fleet_reliability(["demo"], {"demo": version_facts(_data("demo"), NOW)}, NOW)
    tab, mine = _same_as_the_dag_tab("demo", fleet)
    lost = mine["time_lost"]
    assert lost["seconds"] == tab["time_lost"]["seconds"] > 0
    assert lost["breakdown"] == tab["time_lost"]["breakdown"]
    assert lost["estimated"] is False
    assert (lost["runs"], lost["window_runs"]) == (FLEET_DETAIL_RUNS, FLEET_DETAIL_RUNS)


def test_time_lost_is_estimated_from_the_newest_runs(airflow_db):
    _seed(airflow_db, "demo", runs=FLEET_DETAIL_RUNS * 3)
    fleet = fleet_reliability(["demo"], {"demo": version_facts(_data("demo"), NOW)}, NOW)
    lost = fleet["demo"]["time_lost"]
    assert lost["estimated"] is True
    assert (lost["runs"], lost["window_runs"]) == (FLEET_DETAIL_RUNS, FLEET_DETAIL_RUNS * 3)
    # The newest run retried; scaled from the 10 newest runs to the 30 in the window.
    assert lost["breakdown"]["retries"] > 0


def test_stale_data_is_unreliable_on_the_fleet_as_on_the_dag_tab(airflow_db):
    _seed(airflow_db, "hourly", runs=12, failed=(), timetable=HOURLY)
    later = NOW + timedelta(days=1)  # no run for a day, on an hourly schedule
    facts = {"hourly": version_facts(_data("hourly", timetable=HOURLY), later)}
    fleet = fleet_reliability(["hourly"], facts, later)
    _same_as_the_dag_tab("hourly", fleet, later)
    assert fleet["hourly"]["level"] == "unreliable"
    assert fleet["hourly"]["reasons"][0]["code"] == "stale"
    assert fleet["hourly"]["reasons"][0]["text"].endswith("; it runs hourly")

    on_time = fleet_reliability(["hourly"], facts, NOW)
    assert on_time["hourly"]["level"] != "unreliable"


def test_every_run_of_the_window_counts_past_max_runs(airflow_db, monkeypatch):
    # The DAG tab charts at most MAX_RUNS runs but counts all of them, as the fleet does.
    monkeypatch.setattr(reliability, "MAX_RUNS", 6)
    _seed(airflow_db, "busy", runs=12, failed=(10, 11))  # both failures are older than 6 runs
    fleet = fleet_reliability(["busy"], {"busy": version_facts(_data("busy"), NOW)}, NOW)
    tab, mine = _same_as_the_dag_tab("busy", fleet)
    assert mine["runs"] == 12
    assert (tab["window"]["runs"], tab["window"]["chart_runs"]) == (12, 6)
    assert tab["window"]["truncated"]
    summary = tab["summary"]
    assert (summary["succeeded"], summary["failed"]) == (10, 2)
    assert summary["last_failure"] is not None  # older than the charted runs, still found
    assert summary["tasks_finished"] > 0


def test_a_dag_without_runs_has_not_enough_runs(airflow_db):
    _seed(airflow_db, "quiet", runs=0)
    fleet = fleet_reliability(["quiet"], {"quiet": version_facts(_data("quiet"), NOW)}, NOW)
    assert fleet["quiet"]["level"] == "not_enough_runs"
    assert fleet["quiet"]["runs"] == 0
    assert fleet["quiet"]["time_lost"]["seconds"] is None
    assert fleet["quiet"]["time_lost"]["reason"] == "no_runs"


def test_unknown_facts_mean_never_stale_and_no_time_lost(airflow_db):
    _seed(airflow_db, "hourly", runs=8, failed=(), timetable=HOURLY)
    later = NOW + timedelta(days=1)
    fleet = fleet_reliability(["hourly", "missing"], {"hourly": None}, later)
    assert fleet["hourly"]["level"] != "unreliable"
    assert fleet["hourly"]["time_lost"] is None
    no_graph = VersionFacts(Graph(), None, None, None)
    assert fleet_reliability(["hourly"], {"hourly": no_graph}, later)["hourly"]["time_lost"] is None
    assert fleet["missing"]["level"] == "not_enough_runs"


def test_no_dags_needs_no_query(airflow_db):
    statements = _count_queries(airflow_db)
    assert fleet_reliability([], {}, NOW) == {}
    assert statements == []


@pytest.mark.parametrize("dags", [1, 3, 30])
def test_the_number_of_queries_does_not_grow_with_the_fleet(airflow_db, dags):
    ids = [f"dag_{i}" for i in range(dags)]
    for dag_id in ids:
        _seed(airflow_db, dag_id, runs=4, tasks=3)
    facts = {d: version_facts(_data(d, tasks=3), NOW) for d in ids}
    statements = _count_queries(airflow_db)
    fleet = fleet_reliability(ids, facts, NOW)
    assert 1 <= len(statements) <= MAX_QUERIES, statements
    assert set(fleet) == set(ids)
    json.dumps(fleet)  # plain JSON for the fleet response


def _task_counts(statements):
    return [s for s in statements if "task_instance" in s and "GROUP BY" in s]


def test_retries_are_counted_only_where_the_level_depends_on_them(airflow_db):
    _seed(airflow_db, "broken", runs=12, failed=(0,))
    _seed(airflow_db, "new", runs=3, failed=())
    _seed(airflow_db, "steady", runs=12, failed=())
    facts = {d: version_facts(_data(d), NOW) for d in ("broken", "new", "steady")}
    statements = _count_queries(airflow_db)
    fleet = fleet_reliability(["broken", "new"], facts, NOW)
    assert _task_counts(statements) == []
    for dag_id in fleet:
        _same_as_the_dag_tab(dag_id, fleet)

    statements.clear()
    fleet = fleet_reliability(["broken", "new", "steady"], facts, NOW)
    (counted,) = _task_counts(statements)
    assert "row_number" not in counted.lower()  # not sorted for the newest runs first
    for dag_id in fleet:
        _same_as_the_dag_tab(dag_id, fleet)
    assert "retry_rate" in [r["code"] for r in fleet["steady"]["reasons"]]


def test_tries_are_read_in_batches_of_runs(airflow_db, monkeypatch):
    ids = ["a", "b", "c"]
    for dag_id in ids:
        _seed(airflow_db, dag_id, runs=4)
    facts = {d: version_facts(_data(d), NOW) for d in ids}
    statements = _count_queries(airflow_db)
    whole = fleet_reliability(ids, facts, NOW)
    one_batch = len(statements)
    assert whole["a"]["time_lost"]["seconds"] > 0

    statements.clear()
    monkeypatch.setattr(reliability, "FLEET_RUN_BATCH", 5)  # 12 runs: 5, 5 and 2
    assert fleet_reliability(ids, facts, NOW) == whole
    per_batch = 2 if any("task_instance_history" in s for s in statements) else 1
    assert len(statements) == one_batch + 2 * per_batch
    tries = [s for s in statements if "max_tries" in s]
    assert len(tries) == 3 * per_batch
    assert not any("row_number" in s.lower() for s in tries)


# --- the task counts are kept for a while ---------------------------------------------------


@pytest.fixture
def task_counts(monkeypatch):
    counts = reliability.TaskCounts()
    monkeypatch.setattr(reliability, "_task_counts", counts)
    return counts


def test_a_warm_cache_skips_the_task_counts_and_changes_nothing(airflow_db, task_counts):
    _seed(airflow_db, "steady", runs=12, failed=())
    facts = {"steady": version_facts(_data("steady"), NOW)}
    live = fleet_reliability(["steady"], facts, NOW)
    statements = _count_queries(airflow_db)
    assert fleet_reliability(["steady"], facts, NOW, cache_seconds=60) == live
    assert len(_task_counts(statements)) == 1
    statements.clear()
    assert fleet_reliability(["steady"], facts, NOW, cache_seconds=60) == live
    assert _task_counts(statements) == []
    fleet_reliability(["steady"], facts, NOW)  # 0, the default: always counted
    assert len(_task_counts(statements)) == 1


def test_the_dag_tab_and_the_fleet_share_the_task_counts(airflow_db, task_counts, monkeypatch):
    monkeypatch.setattr(reliability, "MAX_RUNS", 6)  # so the DAG tab counts its window too
    _seed(airflow_db, "busy", runs=12, failed=())
    fleet_reliability(["busy"], {}, NOW, cache_seconds=60)
    monkeypatch.setattr(task_counts, "_refresh", lambda *a: pytest.fail("counted again"))
    totals = reliability.read_reliability("busy", NOW, cache_seconds=60).totals
    assert (totals.tasks_finished, totals.tasks_retried) == (24, 2)


def test_only_missing_and_expired_dags_are_counted(task_counts, monkeypatch):
    clock, asked = [1000.0], []
    monkeypatch.setattr(reliability.time, "monotonic", lambda: clock[0])

    def count(session, dag_ids, since):
        asked.append(list(dag_ids))
        return {d: (len(asked), 0) for d in dag_ids}

    monkeypatch.setattr(task_counts, "_refresh", count)
    task_counts.get(None, ["a"], NOW, 60)
    clock[0] += 30
    assert task_counts.get(None, ["a", "b"], NOW, 60) == {"a": (1, 0), "b": (2, 0)}
    clock[0] += 40  # a is 70 seconds old, b 40
    assert task_counts.get(None, ["a", "b"], NOW, 60) == {"a": (3, 0), "b": (2, 0)}
    assert asked == [["a"], ["b"], ["a"]]
    assert task_counts.get(None, ["b"], NOW, 60) == {"b": (2, 0)}  # only what was asked for


def test_requests_that_arrive_together_count_once(task_counts, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    ready, asked = threading.Barrier(4), []

    def count(session, dag_ids, since):
        asked.append(list(dag_ids))
        threading.Event().wait(0.1)  # long enough for the others to arrive
        return dict.fromkeys(dag_ids, (5, 1))

    def request(_):
        ready.wait()
        return task_counts.get(None, ["a"], NOW, 60)

    monkeypatch.setattr(task_counts, "_refresh", count)
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(request, range(4))) == [{"a": (5, 1)}] * 4
    assert asked == [["a"]]


def test_only_the_days_whose_runs_changed_are_counted_again(airflow_db, task_counts, monkeypatch):
    from airflow.models.dagrun import DagRun
    from airflow.models.taskinstance import TaskInstance
    from airflow.utils.session import create_session
    from sqlalchemy import update

    clock = [1000.0]
    monkeypatch.setattr(reliability.time, "monotonic", lambda: clock[0])
    _seed(airflow_db, "busy", runs=72, failed=())  # hourly: three days and more
    _seed(airflow_db, "other", runs=30, failed=())
    since = NOW - timedelta(days=30)
    ids = ["busy", "other"]
    counted = []
    real = task_counts._count_where
    monkeypatch.setattr(
        task_counts, "_count_where", lambda *a: counted.append(real(*a)) or counted[-1]
    )

    def refreshed():
        clock[0] += 100
        counted.clear()
        with create_session() as session:
            kept = task_counts.get(session, ids, since, 60)
            days = [key for found in counted for key in found]
            assert kept == task_counts.get(session, ids, since)  # what counting it all says
        return kept, days

    first, days = refreshed()
    assert first == {"busy": (144, 2), "other": (60, 2)} and len(days) >= 5
    assert refreshed() == (first, [])  # nothing ran: no task instance is read

    # An old run is cleared and runs again: it leaves its day and ends today, retried.
    old = [DagRun.dag_id == "busy", DagRun.run_id == "run_60"]
    with airflow_db.begin() as conn:
        conn.execute(update(DagRun).where(*old).values(state="running", end_date=None))
    during, days = refreshed()
    assert during["busy"] == (142, 2) and len(days) == 1
    with airflow_db.begin() as conn:
        conn.execute(update(DagRun).where(*old).values(state="success", end_date=NOW))
        conn.execute(
            update(TaskInstance.__table__)
            .where(TaskInstance.dag_id == "busy", TaskInstance.run_id == "run_60")
            .values(try_number=2)
        )
    after, days = refreshed()
    assert after == {"busy": (144, 4), "other": (60, 2)} and {d for d, _ in days} == {"busy"}
    assert len(days) == 1

    since = NOW - timedelta(hours=40)  # the window moves on: old days go, one is cut short
    moved, days = refreshed()
    assert moved["busy"][0] < 144 and len(days) <= 1


def test_a_failed_count_is_not_kept_and_the_cache_is_bounded(monkeypatch):
    counts = reliability.TaskCounts(max_entries=2)

    def boom(*args):
        raise RuntimeError("database is down")

    monkeypatch.setattr(counts, "_refresh", boom)
    with pytest.raises(RuntimeError):
        counts.get(None, ["a"], NOW, 60)
    monkeypatch.setattr(counts, "_refresh", lambda s, ids, since: dict.fromkeys(ids, (1, 0)))
    assert set(counts.get(None, ["a", "b", "c"], NOW, 60)) == {"a", "b", "c"}
    assert set(counts._data) == {"b", "c"}


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [(None, 600), ("", 600), ("0", 0), (" 90 ", 90), ("-1", 600), ("soon", 600), ("1.5", 600)],
)
def test_the_cache_time_is_a_setting(raw, seconds, caplog):
    from dagwick.settings import parse_reliability_cache_seconds

    assert parse_reliability_cache_seconds(raw) == seconds
    assert ("reliability_cache_seconds" in caplog.text) == (raw in ("-1", "soon", "1.5"))


# --- the fleet endpoint --------------------------------------------------------------------


def _fake_sdm(monkeypatch, dag, data):
    from types import SimpleNamespace

    from airflow.models import serialized_dag

    fake = SimpleNamespace(dag_hash="h1", dag=dag, data=data)
    monkeypatch.setattr(serialized_dag.SerializedDagModel, "get", lambda dag_id: fake)
    return fake


def test_scoring_a_dag_keeps_its_version_facts_for_the_fleet(monkeypatch, shining):
    from dagwick import api

    _fake_sdm(monkeypatch, shining, _data("demo", tasks=3, timetable=HOURLY))
    monkeypatch.setattr(api, "_cache", api._ScoreCache())
    monkeypatch.setattr(api, "_dags_per_file", lambda filelocs=None: {shining.fileloc: 1})
    assert api._score_by_id("demo")["grade"] == "A"
    facts = api._cache.facts("demo")
    assert facts.interval == 3600
    assert set(facts.graph.upstream) == {"t0", "t1", "t2"}
    assert api._cache.facts("never_scored") is None


def test_unreadable_version_facts_never_break_a_score(monkeypatch, shining):
    from dagwick import api

    def boom(data, now=None):
        raise ValueError("a timetable from the future")

    _fake_sdm(monkeypatch, shining, _data("demo"))
    monkeypatch.setattr(api, "_cache", api._ScoreCache())
    monkeypatch.setattr(api, "_dags_per_file", lambda filelocs=None: {shining.fileloc: 1})
    monkeypatch.setattr(reliability, "version_facts", boom)
    assert api._score_by_id("demo")["grade"] == "A"
    assert api._cache.facts("demo") is None


def test_fleet_entry_carries_reliability_only_when_it_was_read(average):
    from dagwick.api import fleet_entry
    from dagwick.core import score_dag

    report = score_dag(average)
    found = {"level": "reliable", "label": "Reliable", "reasons": [], "runs": 9, "time_lost": None}
    assert fleet_entry("d", False, "", report, reliability=found)["reliability"] == found
    assert "reliability" not in fleet_entry("d", False, "", report)


def test_fleet_reliability_degrades_to_nothing_when_the_database_fails(monkeypatch, caplog):
    from dagwick import api

    def boom(*args, **kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr(reliability, "fleet_reliability", boom)
    assert api._fleet_reliability(["a"]) == {}
    assert "could not read run reliability for the fleet" in caplog.text


def test_the_fleet_endpoint_adds_reliability_to_every_dag(airflow_db, monkeypatch, average):
    from airflow.api_fastapi import app as airflow_app

    from dagwick import api
    from dagwick.core import score_dag

    ids = ["alpha", "beta"]
    for dag_id in ids:
        _seed(airflow_db, dag_id, runs=6)
        _dag_row(airflow_db, dag_id, paused=False)

    class Manager:
        def get_authorized_dag_ids(self, user, method):
            return set(ids)

    def score(dag_id, *args):
        api._cache.put_sensors(dag_id, "h", None, version_facts(_data(dag_id), NOW))
        return score_dag(average)

    monkeypatch.setattr(airflow_app, "get_auth_manager", lambda: Manager())
    monkeypatch.setattr(api, "_cache", api._ScoreCache())
    monkeypatch.setattr(api, "_score_by_id", score)
    found = api.fleet(user=object())
    assert [d["dag_id"] for d in found["dags"]] == ids
    ui = interfaces(TYPES.read_text("utf-8"))
    for dag in found["dags"]:
        # The fields ui/src/types.ts declares, so the fleet page reads what the server sends.
        assert set(dag["reliability"]) == ui["FleetReliability"]
        assert set(dag["reliability"]["time_lost"]) == ui["FleetTimeLost"]
        assert set(dag["reliability"]["time_lost"]["breakdown"]) == ui["TimeLostParts"]
    json.dumps(found)


def _fleet_api(airflow_db, monkeypatch, average, allowed):
    """The api module on seeded DAGs, for a user who may read the ids in ``allowed``."""
    from airflow.api_fastapi import app as airflow_app

    from dagwick import api
    from dagwick.core import score_dag

    class Manager:
        def get_authorized_dag_ids(self, user, method):
            return set(allowed)

    monkeypatch.setattr(airflow_app, "get_auth_manager", lambda: Manager())
    monkeypatch.setattr(api, "_cache", api._ScoreCache())
    monkeypatch.setattr(api, "_score_by_id", lambda dag_id, *args: score_dag(average))
    monkeypatch.setattr(reliability, "_task_counts", reliability.TaskCounts())
    return api


def test_the_scores_do_not_wait_for_reliability(airflow_db, monkeypatch, average):
    api = _fleet_api(airflow_db, monkeypatch, average, ["alpha"])
    _seed(airflow_db, "alpha", runs=6)
    _dag_row(airflow_db, "alpha", paused=False)
    monkeypatch.setattr(api, "_read_fleet_reliability", lambda ids: pytest.fail("was read"))
    (dag,) = api.fleet(user=object(), with_reliability=False)["dags"]
    assert dag["dag_id"] == "alpha" and "reliability" not in dag


def test_fleet_reliability_only_has_the_dags_the_user_may_read(airflow_db, monkeypatch, average):
    allowed = ["alpha", "beta"]
    api = _fleet_api(airflow_db, monkeypatch, average, allowed)
    for dag_id in allowed:
        _seed(airflow_db, dag_id, runs=12, failed=())
        _dag_row(airflow_db, dag_id, paused=False)
    assert set(api.fleet_run_reliability(user=object())["dags"]) == {"alpha", "beta"}
    allowed.remove("beta")  # another user, on the cache the first one filled
    assert set(api.fleet_run_reliability(user=object())["dags"]) == {"alpha"}
    allowed.clear()
    assert api.fleet_run_reliability(user=object()) == {"dags": {}}


def test_fleet_reliability_loads_the_facts_another_worker_cached(airflow_db, monkeypatch, average):
    """This worker scored nothing: without the DAG's facts it would never be stale."""
    api = _fleet_api(airflow_db, monkeypatch, average, ["hourly"])
    _seed(airflow_db, "hourly", runs=12, failed=(), timetable=HOURLY)  # NOW is long past
    _dag_row(airflow_db, "hourly", paused=False)
    monkeypatch.setattr(api, "_latest_dag_hashes", lambda ids: dict.fromkeys(ids, "h"))
    real = reliability.fleet_reliability
    later = NOW + timedelta(days=1)
    monkeypatch.setattr(
        reliability, "fleet_reliability", lambda ids, facts, **kw: real(ids, facts, later, **kw)
    )
    found = api.fleet_run_reliability(user=object())["dags"]["hourly"]
    assert found["reasons"][0]["code"] == "stale"
    assert found["time_lost"]["seconds"] is not None
    statements = _count_queries(airflow_db)
    api._load_missing_facts(["hourly"])
    assert statements == []  # cached now


def test_a_failed_fleet_reliability_read_leaks_nothing(airflow_db, monkeypatch, average):
    from fastapi import HTTPException

    api = _fleet_api(airflow_db, monkeypatch, average, [])

    def boom(dag_ids):
        raise RuntimeError("secret")

    monkeypatch.setattr(api, "_read_fleet_reliability", boom)
    with pytest.raises(HTTPException) as error:
        api.fleet_run_reliability(user=object())
    assert error.value.status_code == 500 and "secret" not in error.value.detail
