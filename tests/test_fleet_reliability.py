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
