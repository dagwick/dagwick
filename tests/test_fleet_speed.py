"""The fleet page reads once what it used to read for every DAG.

Each batched or shared read must give what the one-DAG read gives: these tests seed
Airflow's real tables (SQLite), compare the two, and count the queries. The page's
output for a whole fleet is compared before and after in the PR, not here.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_reliability_data import _count_queries, _ti_id

from dagwick import api, freshness
from dagwick.checks import _secrets, _source
from dagwick.freshness import Schedule

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)

# --- the latest version hash of every DAG -----------------------------------------------------


def _version(engine, dag_id: str, number: int, dag_hash: str | None) -> None:
    """A DAG version, serialized with ``dag_hash`` (None: the version has no serialized row)."""
    from airflow.models.dag_version import DagVersion
    from airflow.models.serialized_dag import SerializedDagModel
    from sqlalchemy import insert

    version = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            insert(DagVersion.__table__),
            [{"id": version, "dag_id": dag_id, "version_number": number}],
        )
        if dag_hash is not None:
            conn.execute(
                insert(SerializedDagModel.__table__),
                [
                    {
                        "id": uuid.uuid4(),
                        "dag_id": dag_id,
                        "data": {"dag": {"dag_id": dag_id}},
                        "dag_hash": dag_hash,
                        "dag_version_id": version,
                        "created_at": NOW,
                        "last_updated": NOW,
                    }
                ],
            )


def test_the_fleet_reads_every_latest_hash_in_one_query(airflow_db):
    _version(airflow_db, "two_versions", 1, "old")
    _version(airflow_db, "two_versions", 2, "new")
    _version(airflow_db, "one_version", 1, "only")
    _version(airflow_db, "newest_not_serialized", 1, "serialized")
    _version(airflow_db, "newest_not_serialized", 2, None)
    ids = ["two_versions", "one_version", "newest_not_serialized", "never_parsed"]

    statements = _count_queries(airflow_db)
    hashes = api._latest_dag_hashes(ids)
    assert len(statements) == 1
    assert hashes == {
        "two_versions": "new",
        "one_version": "only",
        "newest_not_serialized": "serialized",
    }
    # The same as reading them one by one.
    assert {d: api._latest_dag_hash(d) for d in hashes} == hashes
    assert api._latest_dag_hash("never_parsed") is None


def test_no_dags_need_no_hash_query(airflow_db):
    statements = _count_queries(airflow_db)
    assert api._latest_dag_hashes([]) == {}
    assert statements == []


# --- the sensor history of every DAG with sensors ---------------------------------------------


def _try(engine, dag_id: str, task_id: str, seconds: float, *, run: str, state="success"):
    """A finished try of ``task_id``; returns its id."""
    from airflow.models.taskinstance import TaskInstance
    from sqlalchemy import insert

    ti = _ti_id()
    end = NOW - timedelta(hours=1)
    with engine.begin() as conn:
        conn.execute(
            insert(TaskInstance.__table__),
            [
                {
                    "id": ti,
                    "dag_id": dag_id,
                    "run_id": run,
                    "task_id": task_id,
                    "map_index": -1,
                    "pool": "default_pool",
                    "pool_slots": 1,
                    "state": state,
                    "try_number": 1,
                    "max_tries": 0,
                    "start_date": end - timedelta(seconds=seconds),
                    "end_date": end,
                    "duration": seconds,
                    "operator": "PythonSensor",
                }
            ],
        )
    return ti


def _rescheduled(engine, ti) -> None:
    from airflow.models.taskreschedule import TaskReschedule
    from sqlalchemy import insert

    with engine.begin() as conn:
        conn.execute(
            insert(TaskReschedule.__table__),
            [
                {
                    "ti_id": ti,
                    "start_date": NOW,
                    "end_date": NOW,
                    "duration": 1,
                    "reschedule_date": NOW,
                }
            ],
        )


def test_the_fleet_reads_every_sensor_history_in_two_queries(airflow_db):
    # Two DAGs share a sensor's task_id; a third has a plain task by that name, which
    # must not count; a failed try never counts for the typical wait.
    for run, seconds in (("r1", 60), ("r2", 120), ("r3", 600)):
        _try(airflow_db, "a", "wait", seconds, run=run)
    _try(airflow_db, "a", "wait", 5, run="r4", state="failed")
    _rescheduled(airflow_db, _try(airflow_db, "b", "wait", 30, run="r1"))
    _try(airflow_db, "b", "poke_file", 10, run="r1")
    _try(airflow_db, "c", "wait", 9999, run="r1")
    sensors = {"a": ("wait",), "b": ("wait", "poke_file", "never_ran")}

    statements = _count_queries(airflow_db)
    batched = api._fleet_sensor_runs(sensors)
    assert len(statements) == 2
    assert batched == {
        "a": {"wait": (120.0, False)},
        "b": {"wait": (30.0, True), "poke_file": (10.0, False), "never_ran": (None, False)},
    }
    # The same as reading them DAG by DAG.
    assert {d: api._sensor_runs(d, tasks) for d, tasks in sensors.items()} == batched


def test_no_sensors_need_no_sensor_query(airflow_db):
    statements = _count_queries(airflow_db)
    assert api._fleet_sensor_runs({}) == {}
    assert api._fleet_sensor_runs({"a": ()}) == {}
    assert statements == []


@pytest.mark.parametrize("read", ["hashes", "sensors"])
def test_batched_reads_degrade_to_reading_dag_by_dag(monkeypatch, read):
    from airflow.utils import session as airflow_session

    def boom():
        raise RuntimeError("database is down")

    monkeypatch.setattr(airflow_session, "create_session", boom)
    if read == "hashes":
        assert api._latest_dag_hashes(["a"]) == {}  # each DAG then reads its own
    else:
        assert api._fleet_sensor_runs({"a": ("wait",)}) == {}


# --- scoring with what the fleet read once ----------------------------------------------------


def _reads(**kw) -> api._FleetReads:
    return api._FleetReads(
        **{"hashes": {}, "sensor_runs": {}, "default_deferrable": False, "scoring": None, **kw}
    )


@pytest.fixture
def scoring(monkeypatch, shining):
    """``_score_by_id`` on a fake serialized DAG that fails if it reads per DAG what the
    fleet read once."""
    from types import SimpleNamespace

    from airflow.models import serialized_dag

    from dagwick import settings

    fake = SimpleNamespace(dag_hash="h1", dag=shining, data={})
    monkeypatch.setattr(serialized_dag.SerializedDagModel, "get", lambda dag_id: fake)
    monkeypatch.setattr(api, "_cache", api._ScoreCache())
    monkeypatch.setattr(api, "_version_facts", lambda dag_id, data: None)
    monkeypatch.setattr(api, "sensor_task_ids", lambda data: ("wait",))
    monkeypatch.setattr(api, "_typical_runs", lambda dag_ids: {})

    def per_dag(name):
        def fail(*args, **kwargs):
            raise AssertionError(f"read {name} DAG by DAG")

        return fail

    sources = []
    monkeypatch.setattr(api, "_source", lambda dag_id: sources.append(dag_id) or "x = 1\n")
    return SimpleNamespace(
        fake=fake,
        sources=sources,
        per_dag=per_dag,
        scoring=settings.scoring(),
        monkeypatch=monkeypatch,
    )


def test_scoring_uses_the_fleets_hash_settings_and_sensor_history(scoring):
    reads = _reads(scoring=scoring.scoring)
    api._score_by_id("demo", 1, ("src", None), None, reads)  # loads h1, remembers its sensors
    for name in ("_latest_dag_hash", "_sensor_runs", "_default_deferrable"):
        scoring.monkeypatch.setattr(api, name, scoring.per_dag(name))
    scoring.monkeypatch.setattr(api.settings, "scoring", scoring.per_dag("settings"))
    reads = _reads(
        hashes={"demo": "h1"},
        sensor_runs={"demo": {"wait": (700.0, False)}},
        scoring=scoring.scoring,
    )
    report = api._score_by_id("demo", 1, ("src", None), None, reads)
    assert report is not None
    assert ":wait:01:" in next(k for k, _ in api._cache._data.values())  # the slow wait


def test_dags_of_one_file_read_its_source_once(scoring):
    reads = _reads(scoring=scoring.scoring)
    api._score_by_id("first", 2, ("same file", None), None, reads)
    api._score_by_id("second", 2, ("same file", None), None, reads)
    api._score_by_id("other", 1, ("other file", None), None, reads)
    assert scoring.sources == ["first", "other"]
    assert reads.sources == {"same file": "x = 1\n", "other file": "x = 1\n"}


def test_a_dag_without_a_batched_hash_reads_its_own(scoring):
    asked = []
    scoring.monkeypatch.setattr(api, "_latest_dag_hash", lambda d: asked.append(d) or "h1")
    api._score_by_id("demo", 1, (None, None), None, _reads(scoring=scoring.scoring))
    assert asked == ["demo"]


def test_the_fleet_reads_the_sensor_history_of_the_sensors_it_knows(monkeypatch):
    monkeypatch.setattr(api, "_cache", api._ScoreCache())
    api._cache.put_sensors("sensing", "h1", ("wait",))
    api._cache.put_sensors("plain", "h1", None)
    api._cache.put_sensors("moved_on", "h0", ("wait",))
    monkeypatch.setattr(
        api, "_latest_dag_hashes", lambda ids: {"sensing": "h1", "plain": "h1", "moved_on": "h1"}
    )
    asked = []
    monkeypatch.setattr(api, "_fleet_sensor_runs", lambda sensors: asked.append(sensors) or {})
    reads = api._fleet_reads(["sensing", "plain", "moved_on", "new"])
    # Only the sensors known for each DAG's current hash; the others are read when scored.
    assert asked == [{"sensing": ("wait",)}]
    assert reads.hashes == {"sensing": "h1", "plain": "h1", "moved_on": "h1"}


# --- the schedule interval, once per schedule -------------------------------------------------


def test_dags_on_one_schedule_share_its_interval(monkeypatch):
    freshness._cron_interval.cache_clear()
    walked = []
    real = freshness.fire_times
    monkeypatch.setattr(
        freshness, "fire_times", lambda *a, **k: walked.append(a[0]) or real(*a, **k)
    )
    hourly = Schedule(crons=("0 * * * *",))
    for minute in (0, 15, 59):  # many DAGs, read during the same hour
        assert freshness.expected_interval(hourly, NOW.replace(minute=minute)) == 3600
    assert len(walked) == 1
    assert freshness.expected_interval(Schedule(crons=("0 * * * *",)), NOW) == 3600
    assert len(walked) == 1  # an equal schedule is the same schedule
    assert freshness.expected_interval(hourly, NOW + timedelta(hours=1)) == 3600
    assert len(walked) == 2  # the next hour measures again
    assert freshness.expected_interval(Schedule(crons=("0 9 * * 1-5",)), NOW) == 86400
    assert len(walked) == 3


def test_the_interval_is_measured_up_to_the_hour():
    weekdays = Schedule(crons=("0 9 * * 1-5",))
    hour = NOW.replace(minute=0)
    assert freshness.expected_interval(weekdays, hour.replace(minute=42)) == (
        freshness._cron_interval(weekdays.crons, weekdays.tz, hour)
    )


def test_a_naive_time_is_read_as_utc():
    hourly = Schedule(crons=("0 * * * *",))
    assert freshness.expected_interval(hourly, NOW.replace(tzinfo=None)) == 3600


def test_a_time_zone_that_cannot_be_a_cache_key_is_measured_uncached():
    from datetime import tzinfo

    class Unhashable(tzinfo):
        __hash__ = None

        def utcoffset(self, dt):
            return timedelta(0)

        def dst(self, dt):
            return timedelta(0)

    assert freshness.expected_interval(Schedule(crons=("0 * * * *",), tz=Unhashable()), NOW) == 3600


def test_no_cron_and_no_delta_has_no_interval():
    assert freshness.expected_interval(Schedule(), NOW) is None


# --- one file's source, read once for all its DAGs --------------------------------------------

MANY_DAGS = """
from datetime import datetime
from airflow.sdk import DAG, Variable
from airflow.operators.bash import BashOperator

BUCKET = Variable.get("bucket")
default_args = {"depends_on_past": True, "password": "hunter2-real"}

with DAG("one", start_date=datetime.now()):
    pass

with DAG("two", start_date=datetime(2026, 1, 1), default_args=default_args):
    pass

with DAG("three", start_date=datetime(2026, 1, 1)):
    pass
"""


def test_a_file_with_many_dags_is_read_once():
    tree = _source.parse(MANY_DAGS)
    analyses = (
        _source._dags_defined,
        _source._dag_decorator,
        _source._start_date_sites,
        _source._assignments,
        _source._variable_get_lines,
        _source._lines_set_true,
        _source._deprecated_imports,
        _secrets._find_secrets,
    )
    for cached in analyses:
        cached.cache_clear()
    spans, moving = {}, {}
    for dag_id in ("one", "two", "three"):  # what the checks ask for each DAG
        spans[dag_id] = _source.dag_span(tree, dag_id)
        moving[dag_id] = _source.moving_start_dates(tree, spans[dag_id])
        _source.variable_get_lines(tree)
        _source.lines_set_true(tree, frozenset({"depends_on_past"}))
        _source.deprecated_imports(tree)
        _secrets.find_secrets(tree)
    for cached in analyses:
        assert cached.cache_info().misses == 1, cached
    assert spans == {"one": (9, 10), "two": (12, 13), "three": (15, 16)}
    assert moving == {"one": [(9, "datetime.now()")], "two": [], "three": []}


def test_shared_results_are_copies():
    tree = _source.parse(MANY_DAGS)
    for read in (
        _source.variable_get_lines,
        _source.deprecated_imports,
        _secrets.find_secrets,
        lambda t: _source.lines_set_true(t, frozenset({"depends_on_past"})),
    ):
        first = read(tree)
        assert isinstance(first, list)
        first.append("changed by a caller")
        assert "changed by a caller" not in read(tree)


def test_placing_findings_reads_a_file_once():
    from dagwick import core

    core._locator.cache_clear()
    assert core._locator(MANY_DAGS) is core._locator(MANY_DAGS)
    assert core._locator.cache_info().misses == 1
