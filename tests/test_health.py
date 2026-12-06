from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from dagwick.health import MAX_RUNS, success_rate, summarise

NOW = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)


def run(state, days_ago, minutes, naive=False):
    end = NOW - timedelta(days=days_ago)
    start = end - timedelta(minutes=minutes)
    if naive:
        start, end = start.replace(tzinfo=None), end.replace(tzinfo=None)
    return (state, start, end)


def test_no_runs():
    h = summarise([], 0, 0, NOW)
    assert h["runs"] == 0
    assert h["success_rate"] is None and h["retry_rate"] is None
    assert h["median_seconds"] is None and h["duration_trend_pct"] is None
    assert h["last_state"] is None and h["last_end"] is None


def test_success_rate_retries_and_last_run():
    runs = [
        run("failed", 0.5, 3),
        run("success", 1, 10),
        run("success", 2, 10),
        run("success", 3, 10),
    ]
    h = summarise(runs, tasks_finished=40, tasks_retried=4, now=NOW)
    assert (h["runs"], h["succeeded"], h["failed"]) == (4, 3, 1)
    assert h["success_rate"] == 75.0
    assert h["retry_rate"] == 10.0
    assert h["last_state"] == "failed"
    assert h["last_end"] == (NOW - timedelta(days=0.5)).isoformat()


def test_median_uses_recent_successful_runs_and_reports_the_trend():
    recent = [run("success", d, 20) for d in (1, 2, 3)]
    earlier = [run("success", d, 10) for d in (10, 11, 12, 13)]
    h = summarise(recent + earlier + [run("failed", 1.5, 500)], 10, 0, NOW)
    assert h["median_seconds"] == 1200.0
    assert h["duration_trend_pct"] == 100


def test_no_trend_without_enough_runs_on_both_sides():
    runs = [run("success", 1, 20), run("success", 2, 20)] + [
        run("success", d, 10) for d in (10, 11, 12)
    ]
    h = summarise(runs, 5, 0, NOW)
    assert h["duration_trend_pct"] is None
    assert h["median_seconds"] == 1200.0


def test_median_falls_back_to_earlier_runs_when_nothing_recent():
    h = summarise([run("success", 10, 6), run("success", 12, 8)], 2, 0, NOW)
    assert h["median_seconds"] == 420.0


def test_naive_timestamps_from_sqlite_are_treated_as_utc():
    h = summarise([run("success", 1, 5, naive=True)], 1, 0, NOW)
    assert h["median_seconds"] == 300.0
    assert h["last_end"].endswith("+00:00")


def test_runs_without_timestamps_count_but_have_no_duration():
    h = summarise([("success", None, None)], 1, 0, NOW)
    assert h["runs"] == 1 and h["median_seconds"] is None


def test_truncated_when_the_run_cap_is_hit():
    runs = [run("success", 1, 1)] * MAX_RUNS
    assert summarise(runs, 0, 0, NOW)["truncated"] is True


@pytest.mark.parametrize(
    ("ok", "bad", "rate"), [(0, 0, None), (9, 1, 90.0), (0, 3, 0.0), (2, 1, 66.7)]
)
def test_success_rate(ok, bad, rate):
    assert success_rate(ok, bad) == rate


def test_fleet_entry_carries_health_and_defaults_to_no_runs(average):
    from dagwick.api import fleet_entry
    from dagwick.core import score_dag

    report = score_dag(average)
    with_health = fleet_entry("d", False, "", report, {"runs": 12, "success_rate": 91.7})
    without = fleet_entry("d", False, "", report)
    assert with_health["health"] == {"runs": 12, "success_rate": 91.7}
    assert without["health"] == {"runs": 0, "success_rate": None}


def test_health_endpoint_errors_never_leak_internals(monkeypatch):
    from fastapi import HTTPException

    from dagwick import api, health

    def boom(dag_id):
        raise RuntimeError("postgresql://user:secret@db-host/airflow is unreachable")

    monkeypatch.setattr(health, "dag_health", boom)
    monkeypatch.setattr(api, "_dag_exists", lambda dag_id: True)
    with pytest.raises(HTTPException) as err:
        api.health("any_dag")
    assert err.value.status_code == 500
    assert "secret" not in str(err.value.detail) and "ref " in str(err.value.detail)


def test_fleet_health_degrades_to_nothing_when_the_database_fails(monkeypatch):
    from dagwick import api, health

    def boom(dag_ids):
        raise RuntimeError("database is down")

    monkeypatch.setattr(health, "fleet_success", boom)
    assert api._fleet_health(["a"]) == {}


# --- which tasks make the DAG fail (#148) ----------------------------------------


def fail(run_id, task_id, days_ago, map_index=-1, try_number=1):
    return (run_id, task_id, map_index, try_number, NOW - timedelta(days=days_ago))


def test_failures_rank_culprit_tasks_and_link_to_the_latest_failed_try():
    from dagwick.health import failures

    runs = [
        ("r6", "failed", NOW - timedelta(days=1)),
        ("r5", "failed", NOW - timedelta(days=2)),
        ("r4", "success", NOW - timedelta(days=3)),
        ("r3", "failed", NOW - timedelta(days=4)),
        ("r2", "failed", NOW - timedelta(days=5)),
    ]
    tasks = [
        fail("r6", "load_orders", 1, try_number=3),
        fail("r5", "load_orders", 2),
        fail("r3", "load_orders", 4),
        fail("r2", "extract_api", 5),
        fail("r3", "notify", 4),
    ]
    result = failures(runs, tasks)
    top = result["failing_tasks"]
    assert [t["task_id"] for t in top] == ["load_orders", "notify", "extract_api"]
    assert top[0] == {
        "task_id": "load_orders",
        "failed_runs": 3,
        "share_pct": 75.0,
        "streak_runs": 2,
        "last_failed": (NOW - timedelta(days=1)).isoformat(),
        "last_run_id": "r6",
        "last_map_index": None,
        "last_try_number": 3,
    }
    assert result["failing_tasks_total"] == 3
    assert result["failing_streak"] == {
        "runs": 2,
        "since": (NOW - timedelta(days=2)).isoformat(),
    }


def test_failures_count_a_mapped_task_once_per_run_and_keep_its_map_index():
    from dagwick.health import failures

    runs = [("r2", "failed", NOW - timedelta(days=1)), ("r1", "failed", NOW - timedelta(days=2))]
    tasks = [
        fail("r2", "per_file", 1.1, map_index=0),
        fail("r2", "per_file", 1.0, map_index=7, try_number=2),
        fail("r2", "per_file", 1.2, map_index=3),
        fail("r1", "per_file", 2, map_index=1),
    ]
    (task,) = failures(runs, tasks)["failing_tasks"]
    assert task["failed_runs"] == 2 and task["share_pct"] == 100.0
    assert (task["last_map_index"], task["last_try_number"]) == (7, 2)


def test_failures_ignore_tasks_outside_failed_runs_and_show_only_the_top_three():
    from dagwick.health import TOP_FAILING_TASKS, failures

    runs = [("ok", "success", NOW), ("bad", "failed", NOW - timedelta(days=1))]
    tasks = [fail("ok", "flaky_but_retried", 0)] + [
        fail("bad", f"t{i}", 1 + i / 10) for i in range(5)
    ]
    result = failures(runs, tasks)
    assert [t["task_id"] for t in result["failing_tasks"]] == ["t0", "t1", "t2"]
    assert len(result["failing_tasks"]) == TOP_FAILING_TASKS
    assert result["failing_tasks_total"] == 5
    assert result["failing_streak"] is None  # the latest run succeeded


def test_failures_without_failed_runs():
    from dagwick.health import failures

    assert failures([], []) == {
        "failing_tasks": [],
        "failing_tasks_total": 0,
        "failing_streak": None,
    }


@pytest.fixture
def airflow_db(monkeypatch):
    """A throwaway SQLite database with Airflow's real tables for this Airflow version."""
    from contextlib import contextmanager

    from airflow.models import import_all_models
    from airflow.models.base import Base
    from airflow.utils import session as airflow_session
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    @contextmanager
    def create_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(airflow_session, "create_session", create_session)
    yield engine
    engine.dispose()


def test_dag_health_reads_failing_tasks_from_the_database(airflow_db):
    from airflow.models.dagrun import DagRun
    from airflow.models.taskinstance import TaskInstance
    from sqlalchemy import insert

    from dagwick.health import dag_health

    def dag_run(run_id, state, days_ago, dag_id="etl"):
        end = NOW - timedelta(days=days_ago)
        return {
            "dag_id": dag_id,
            "run_id": run_id,
            "run_type": "scheduled",
            "state": state,
            "start_date": end - timedelta(minutes=5),
            "end_date": end,
            "logical_date": end,
            "data_interval_start": end,
            "data_interval_end": end,
            "run_after": end,
        }

    # Airflow 3.4 stores the map index as ``region_index`` (``map_index`` is a synonym)
    index_column = "region_index" if "region_index" in TaskInstance.__table__.c else "map_index"

    def ti(run_id, task_id, state, days_ago, map_index=-1, try_number=1, dag_id="etl"):
        return {
            index_column: map_index,
            "dag_id": dag_id,
            "run_id": run_id,
            "task_id": task_id,
            "state": state,
            "try_number": try_number,
            "pool": "default_pool",
            "end_date": NOW - timedelta(days=days_ago),
        }

    with airflow_db.begin() as conn:
        conn.execute(
            insert(DagRun.__table__),
            [
                dag_run("r4", "failed", 1),
                dag_run("r3", "failed", 2),
                dag_run("r2", "success", 3),
                dag_run("r1", "failed", 40),  # outside the window
                dag_run("x1", "failed", 1, dag_id="other"),
            ],
        )
        conn.execute(
            insert(TaskInstance.__table__),
            [
                ti("r4", "load_orders", "failed", 1, try_number=2),
                ti("r4", "report", "upstream_failed", 1),
                ti("r3", "split", "failed", 2, map_index=0),
                ti("r3", "split", "failed", 2, map_index=4),
                ti("r3", "load_orders", "failed", 2),
                ti("r2", "load_orders", "success", 3),
                ti("r1", "old_task", "failed", 40),
                ti("x1", "elsewhere", "failed", 1, dag_id="other"),
            ],
        )

    h = dag_health("etl", now=NOW)
    assert h["failed"] == 2 and h["succeeded"] == 1
    tasks = {t["task_id"]: t for t in h["failing_tasks"]}
    assert set(tasks) == {"load_orders", "split"}  # never upstream_failed, other DAGs or old runs
    assert tasks["load_orders"]["failed_runs"] == 2
    assert tasks["load_orders"]["last_run_id"] == "r4"
    assert tasks["load_orders"]["last_try_number"] == 2
    assert tasks["split"]["failed_runs"] == 1
    assert tasks["split"]["last_map_index"] in (0, 4)
    assert h["failing_streak"]["runs"] == 2
    assert h["failing_streak"]["since"] == (NOW - timedelta(days=2)).isoformat()


# --- tasks that only succeed after a retry (#150) ---------------------------------


def retry(run_id, task_id, days_ago, map_index=-1, try_number=2):
    return (run_id, task_id, map_index, try_number, NOW - timedelta(days=days_ago))


def test_flakiness_ranks_retried_tasks_and_links_to_the_failed_try():
    from dagwick.health import flakiness

    runs = [(f"r{i}", "success", "v1") for i in range(4, 0, -1)]
    retried = [
        retry("r4", "call_api", 1, try_number=3),
        retry("r2", "call_api", 3),
        retry("r1", "call_api", 4),
        retry("r3", "load", 2),
        retry("gone", "load", 50),  # not a finished run in the window
    ]
    result = flakiness(runs, retried)
    assert [t["task_id"] for t in result["flaky_tasks"]] == ["call_api", "load"]
    assert result["flaky_tasks"][0] == {
        "task_id": "call_api",
        "retried_runs": 3,
        "share_pct": 75.0,
        "last_retried": (NOW - timedelta(days=1)).isoformat(),
        "last_run_id": "r4",
        "last_map_index": None,
        "failed_try_number": 2,  # the try before the one that succeeded
    }
    assert result["flaky_tasks"][1]["retried_runs"] == 1
    assert result["flaky_tasks_total"] == 2
    assert result["flaky_runs"] == []


def test_flakiness_counts_a_mapped_task_once_per_run_and_caps_the_list():
    from dagwick.health import TOP_FLAKY_TASKS, flakiness

    runs = [("r2", "success", None), ("r1", "failed", None)]
    retried = [
        retry("r2", "per_file", 1.2, map_index=0),
        retry("r2", "per_file", 1.0, map_index=5, try_number=4),
        retry("r1", "per_file", 2, map_index=1),
    ] + [retry("r1", f"t{i}", 2 + i / 10) for i in range(4)]
    result = flakiness(runs, retried)
    top = result["flaky_tasks"][0]
    assert top["task_id"] == "per_file" and top["retried_runs"] == 2
    assert (top["last_map_index"], top["failed_try_number"]) == (5, 3)
    assert len(result["flaky_tasks"]) == TOP_FLAKY_TASKS
    assert result["flaky_tasks_total"] == 5


def test_flaky_runs_failed_then_passed_with_the_same_code():
    from dagwick.health import flakiness

    runs = [
        ("r6", "success", "v2"),
        ("r5", "failed", "v1"),  # the next run had new code: a fix, not flakiness
        ("r4", "success", "v1"),
        ("r3", "failed", "v1"),  # flaky: the next run passed on the same version
        ("r2", "failed", "v1"),  # followed by a failure
        ("r1", "success", "v1"),
    ]
    assert flakiness(runs, [])["flaky_runs"] == ["r3"]
    assert flakiness([("r1", "failed", "v1")], [])["flaky_runs"] == []  # newest run


def test_flakiness_without_runs():
    from dagwick.health import flakiness

    assert flakiness([], [retry("r1", "x", 1)]) == {
        "flaky_tasks": [],
        "flaky_tasks_total": 0,
        "flaky_runs": [],
    }


def test_dag_health_reads_flaky_tasks_from_the_database(airflow_db):
    from airflow.models.dagrun import DagRun
    from airflow.models.taskinstance import TaskInstance
    from sqlalchemy import insert

    from dagwick.health import dag_health

    def dag_run(run_id, state, days_ago, dag_id="etl"):
        end = NOW - timedelta(days=days_ago)
        return {
            "dag_id": dag_id,
            "run_id": run_id,
            "run_type": "scheduled",
            "state": state,
            "start_date": end - timedelta(minutes=5),
            "end_date": end,
            "logical_date": end,
            "data_interval_start": end,
            "data_interval_end": end,
            "run_after": end,
        }

    index_column = "region_index" if "region_index" in TaskInstance.__table__.c else "map_index"

    def ti(run_id, task_id, state, days_ago, map_index=-1, try_number=1, dag_id="etl"):
        return {
            index_column: map_index,
            "dag_id": dag_id,
            "run_id": run_id,
            "task_id": task_id,
            "state": state,
            "try_number": try_number,
            "pool": "default_pool",
            "end_date": NOW - timedelta(days=days_ago),
        }

    with airflow_db.begin() as conn:
        conn.execute(
            insert(DagRun.__table__),
            [
                dag_run("r4", "success", 1),
                dag_run("r3", "failed", 2),
                dag_run("r2", "success", 3),
                dag_run("r1", "success", 40),  # outside the window
                dag_run("x1", "success", 1, dag_id="other"),
            ],
        )
        conn.execute(
            insert(TaskInstance.__table__),
            [
                ti("r4", "call_api", "success", 1, try_number=3),
                ti("r2", "call_api", "success", 3, try_number=2),
                ti("r3", "call_api", "failed", 2, try_number=3),  # retried, still failed
                ti("r4", "split", "success", 1, map_index=2, try_number=2),
                ti("r4", "split", "success", 1, map_index=3, try_number=2),
                ti("r4", "load", "success", 1),  # first try
                ti("r1", "old_task", "success", 40, try_number=2),
                ti("x1", "elsewhere", "success", 1, try_number=2, dag_id="other"),
            ],
        )

    h = dag_health("etl", now=NOW)
    tasks = {t["task_id"]: t for t in h["flaky_tasks"]}
    assert set(tasks) == {"call_api", "split"}
    assert tasks["call_api"]["retried_runs"] == 2
    assert tasks["call_api"]["share_pct"] == round(2 / 3 * 100, 1)
    assert (tasks["call_api"]["last_run_id"], tasks["call_api"]["failed_try_number"]) == ("r4", 2)
    assert tasks["split"]["retried_runs"] == 1
    assert tasks["split"]["last_map_index"] in (2, 3)
    assert h["flaky_tasks_total"] == 2
    assert h["flaky_runs"] == 1  # r3 failed, r4 passed with the same (unset) version
    assert [s["flaky"] for s in h["strip"]] == [False, True, False]
