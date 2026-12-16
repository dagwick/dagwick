"""Run reliability data and the /reliability endpoint (#167).

The pure part (``summarise_reliability``) is tested with plain records; the reads
(``fetch_reliability``) against Airflow's real tables in a throwaway SQLite database.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dagwick.reliability import (
    DETAIL_RUNS,
    MAX_RUNS,
    Graph,
    Run,
    Try,
    WindowTotals,
    fetch_reliability,
    summarise_reliability,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SECTIONS = {"window", "level", "summary", "critical_path", "drift", "retries", "time_lost"}
GRAPH = Graph({"extract": frozenset(), "load": frozenset({"extract"})})


@pytest.fixture(scope="module")
def schema():
    import jsonschema  # installed with Airflow in the dev environment

    path = Path(__file__).parent / "schemas" / "reliability.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    validator = jsonschema.validators.validator_for(document)
    validator.check_schema(document)
    return validator(document, format_checker=jsonschema.FormatChecker())


def _check(result, schema):
    assert set(result) == SECTIONS
    schema.validate(result)
    json.dumps(result)  # plain JSON: no datetimes or dataclasses left
    return result


def _run(i: int, state: str = "success", **kw) -> Run:
    start = NOW - timedelta(hours=i + 1)
    defaults = {"start": start, "end": start + timedelta(minutes=5)}
    return Run(f"r{i}", state, **{**defaults, **kw})


def _tries(run: Run, **kw) -> list[Try]:
    """extract then load, back to back, each queued a second before it starts."""
    s = run.start
    return [
        Try(
            run.run_id,
            "extract",
            1,
            "success",
            s,
            s + timedelta(minutes=2),
            queued=s - timedelta(seconds=1),
            **kw,
        ),
        Try(
            run.run_id,
            "load",
            1,
            "success",
            s + timedelta(minutes=2),
            s + timedelta(minutes=5),
            queued=s + timedelta(minutes=2) - timedelta(seconds=1),
            **kw,
        ),
    ]


# --- the pure part ---------------------------------------------------------------------


def test_a_dag_without_runs_says_why_in_every_section(schema):
    result = _check(summarise_reliability([], [], Graph(), NOW), schema)
    assert result["window"] == {
        "days": 30,
        "runs": 0,
        "chart_runs": 0,
        "detail_runs": 0,
        "truncated": False,
        "generated_at": "2026-12-01T12:00:00+00:00",
        "graph_version": None,
        "graph_versions": {"latest": 0, "older": 0, "unknown": 0},
        "paused": None,
    }
    assert result["summary"]["reason"] == "no_runs"
    assert result["summary"]["success_rate"] is None
    assert result["critical_path"]["reason"] == "no_successful_runs"
    assert result["time_lost"]["reason"] == "no_runs"
    assert result["level"]["level"] == "not_enough_runs"
    assert result["retries"] == {"tasks": [], "flaky_runs": None, "reason": "no_runs"}
    assert result["drift"]["reason"] == "no_runs"


def test_one_run(schema):
    run = _run(0, tasks_finished=2, tasks_retried=0)
    result = _check(summarise_reliability([run], _tries(run), GRAPH, NOW), schema)
    assert result["window"]["runs"] == result["window"]["detail_runs"] == 1
    summary = result["summary"]
    assert (summary["runs"], summary["succeeded"], summary["failed"]) == (1, 1, 0)
    assert summary["success_rate"] == 100.0
    assert summary["retry_rate"] == 0.0
    assert summary["last_run"] == {"run_id": "r0", "state": "success", "end": _iso(run.end)}
    assert summary["last_failure"] is None
    assert result["critical_path"]["path"] == ["extract", "load"]
    assert result["critical_path"]["duration_seconds"] == 300.0


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def test_520_runs_count_them_all_and_chart_the_newest_500(schema):
    runs = [
        _run(i, "failed" if i % 10 == 0 else "success", tasks_finished=2, tasks_retried=i % 2)
        for i in range(MAX_RUNS + 20)
    ]
    tries = [t for r in runs for t in _tries(r)]
    result = _check(summarise_reliability(runs[::-1], tries, GRAPH, NOW), schema)
    window = result["window"]
    assert (window["runs"], window["chart_runs"], window["detail_runs"]) == (520, MAX_RUNS, 60)
    assert window["truncated"]  # the charts read fewer runs than the window has
    summary = result["summary"]  # every run of the window, not only the charted ones
    assert summary["failed"] == 52 and summary["succeeded"] == 468
    assert summary["success_rate"] == 90.0
    assert summary["tasks_retried"] == 260 and summary["retry_rate"] == 25.0
    assert summary["last_run"]["run_id"] == "r0"  # newest first, whatever the order given
    assert summary["last_failure"]["run_id"] == "r0"
    # Only the detail runs' tries are measured; the total is scaled to the window.
    assert result["time_lost"]["runs"] == DETAIL_RUNS
    assert result["time_lost"]["window_runs"] == 520


def test_mapped_tasks_keep_their_map_index(schema):
    run = _run(0)
    s = run.start
    tries = [
        Try("r0", "extract", 1, "success", s, s + timedelta(minutes=1)),
        *(
            Try(
                "r0",
                "load",
                1,
                "success",
                s + timedelta(minutes=1),
                s + timedelta(minutes=2 + i),
                map_index=i,
            )
            for i in range(3)
        ),
    ]
    result = _check(summarise_reliability([run], tries, GRAPH, NOW), schema)
    path = result["critical_path"]
    assert path["path"] == ["extract", "load"]
    load = next(t for t in path["tasks"] if t["task_id"] == "load")
    assert load["mapped"] == 3 and load["map_index"] == 2  # the instance that finished last


def test_missing_timestamps_are_unknown_not_zero(schema):
    runs = [
        Run("r0", "success"),  # no start, no end, no counts
        _run(1, "failed", tasks_finished=None, tasks_retried=None),
        _run(2, tasks_finished=4, tasks_retried=1),
    ]
    tries = [
        Try("r0", "extract", 1, "success"),  # never recorded a start
        Try("r1", "extract", 1, "failed", runs[1].start, None),  # no end
    ]
    result = _check(summarise_reliability(runs, tries, GRAPH, NOW), schema)
    summary = result["summary"]
    assert summary["last_run"]["run_id"] == "r1"  # the run without an end goes last
    assert summary["last_failure"] == {"run_id": "r1", "state": "failed", "end": _iso(runs[1].end)}
    # Runs whose task counts weren't read are left out of the retry rate, not counted as 0.
    assert (summary["tasks_finished"], summary["tasks_retried"]) == (4, 1)
    assert summary["retry_rate"] == 25.0
    assert result["time_lost"]["seconds"] is None or result["time_lost"]["reason"] is not None


def test_runs_on_a_changed_dag_version_use_their_own_graph(schema):
    old = Graph({"extract": frozenset(), "load": frozenset()})  # load didn't wait then
    runs = [_run(0, version="v2"), _run(1, version="v1"), _run(2, version=None)]
    tries = [t for r in runs for t in _tries(r)]
    result = _check(
        summarise_reliability(runs, tries, GRAPH, NOW, graphs={"v1": old}, graph_version="v2"),
        schema,
    )
    assert result["window"]["graph_version"] == "v2"
    assert result["window"]["graph_versions"] == {"latest": 1, "older": 1, "unknown": 1}


def test_tries_of_runs_outside_the_detail_are_ignored(schema):
    runs = [_run(i) for i in range(DETAIL_RUNS + 1)]
    oldest = runs[-1]
    tries = _tries(oldest)
    result = _check(summarise_reliability(runs, tries, GRAPH, NOW), schema)
    assert result["critical_path"]["reason"] == "no_successful_runs"


# --- the reads -------------------------------------------------------------------------


def _earlier_try_table():
    try:
        from airflow.models.taskinstancehistory import TaskInstanceHistory
    except ImportError:  # 3.4: archived task_instance rows
        return None
    return TaskInstanceHistory


def _seed(
    engine,
    dag_id: str = "demo",
    runs: int = 3,
    tasks: int = 2,
    version=None,
    failed=(2,),
    timetable=None,
):
    """Runs of extract_0 -> extract_1 -> ..., each task's first try of the newest run
    failed and was retried; the runs numbered in ``failed`` failed (0 is the newest).
    ``timetable`` is the serialized DAG's (none: no schedule). Returns the DAG version
    id of the serialized DAG."""
    import uuid

    from airflow.models.dagrun import DagRun
    from airflow.models.serialized_dag import SerializedDagModel
    from airflow.models.taskinstance import TaskInstance
    from sqlalchemy import insert

    version = version or uuid.uuid4()
    names = [f"t{i}" for i in range(tasks)]
    data = {
        "dag": {
            "dag_id": dag_id,
            **({"timetable": timetable} if timetable else {}),
            "tasks": [
                {"__var": {"task_id": n, "downstream_task_ids": names[i + 1 : i + 2]}}
                for i, n in enumerate(names)
            ],
        }
    }
    history = _earlier_try_table()
    with engine.begin() as conn:
        conn.execute(
            insert(SerializedDagModel.__table__),
            [
                {
                    "id": uuid.uuid4(),
                    "dag_id": dag_id,
                    "data": data,
                    "dag_hash": "h",
                    "dag_version_id": version,
                    "created_at": NOW - timedelta(days=40),
                    "last_updated": NOW - timedelta(days=40),
                }
            ],
        )
        dag_runs, current, earlier = [], [], []
        for r in range(runs):
            start = NOW - timedelta(hours=r + 1)
            dag_runs.append(
                {
                    "dag_id": dag_id,
                    "run_id": f"run_{r}",
                    "run_type": "scheduled",
                    "state": "failed" if r in failed else "success",
                    "start_date": start,
                    "end_date": start + timedelta(minutes=tasks),
                    "queued_at": None,  # not recorded: unknown
                    "logical_date": start,
                    "data_interval_start": start,
                    "data_interval_end": start,
                    "run_after": start,
                    "created_dag_version_id": version if r else None,
                }
            )
            for i, name in enumerate(names):
                begin = start + timedelta(minutes=i)
                row = {
                    "id": _ti_id(),
                    "dag_id": dag_id,
                    "run_id": f"run_{r}",
                    "task_id": name,
                    "map_index": -1,
                    "pool": "default_pool",
                    "pool_slots": 1,
                    "state": "success",
                    "try_number": 2 if r == 0 else 1,
                    "max_tries": 1,
                    "start_date": begin + timedelta(seconds=20 if r == 0 else 0),
                    "end_date": begin + timedelta(minutes=1),
                    "queued_dttm": begin + timedelta(seconds=19 if r == 0 else -1),
                    "operator": "EmptyOperator",
                }
                current.append(row)
                if r == 0:
                    first = {**row, "state": "failed", "try_number": 1}
                    first.update(
                        start_date=begin,
                        end_date=begin + timedelta(seconds=10),
                        queued_dttm=begin - timedelta(seconds=1),
                    )
                    earlier.append(first)
        if dag_runs:
            conn.execute(insert(DagRun.__table__), dag_runs)
            conn.execute(insert(TaskInstance.__table__), current)
        if not earlier:
            pass
        elif history is not None:
            conn.execute(
                insert(history.__table__),
                [
                    {
                        **{k: v for k, v in e.items() if k in history.__table__.c and k != "id"},
                        "task_instance_id": e["id"],  # the live try it is an earlier try of
                    }
                    for e in earlier
                ],
            )
        else:
            conn.execute(
                insert(TaskInstance.__table__),
                [
                    {**e, "id": _ti_id(), "working_set": None, "archived_reason": "retry"}
                    for e in earlier
                ],
            )
    return str(version)


def _ti_id():
    """A new task instance id, typed like this Airflow's column (a string on 3.1)."""
    import uuid

    from airflow.models.taskinstance import TaskInstance

    try:
        as_uuid = TaskInstance.__table__.c.id.type.python_type is uuid.UUID
    except NotImplementedError:
        as_uuid = False
    return uuid.uuid4() if as_uuid else str(uuid.uuid4())


def _count_queries(engine):
    from sqlalchemy import event

    statements: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda *a: statements.append(a[2]))
    return statements


def test_fetch_reads_runs_tries_and_graph_in_at_most_four_queries(airflow_db, schema):
    version = _seed(airflow_db)
    statements = _count_queries(airflow_db)
    result = _check(fetch_reliability("demo", NOW), schema)
    assert 1 <= len(statements) <= 4, statements
    assert result["window"]["runs"] == 3 and result["window"]["detail_runs"] == 3
    assert result["window"]["graph_version"] == version
    # run_1 and run_2 name the version; run_0 doesn't (NULL: unknown, latest graph).
    assert result["window"]["graph_versions"] == {"latest": 2, "older": 0, "unknown": 1}
    summary = result["summary"]
    assert (summary["succeeded"], summary["failed"]) == (2, 1)
    # Current tries only: run_0's two retried instances, not their earlier rows.
    assert (summary["tasks_finished"], summary["tasks_retried"]) == (6, 2)
    assert result["critical_path"]["path"] == ["t0", "t1"]
    # The earlier, failed tries were read: retrying cost run_0 time.
    assert result["time_lost"]["breakdown"]["retries"] > 0


def test_fetch_keeps_the_query_budget_for_many_runs(airflow_db):
    _seed(airflow_db, runs=120, tasks=5)
    statements = _count_queries(airflow_db)
    result = fetch_reliability("demo", NOW)
    assert len(statements) <= 4
    assert result["window"]["runs"] == 120 and result["window"]["detail_runs"] == DETAIL_RUNS


def test_fetch_of_a_dag_without_a_serialized_version_is_none(airflow_db):
    assert fetch_reliability("missing", NOW) is None


def _dag_row(engine, dag_id: str, paused: bool) -> None:
    """The DAG's row in the ``dag`` table, with what this Airflow version requires."""
    from airflow.models.dag import DagModel
    from sqlalchemy import insert

    row = {
        "dag_id": dag_id,
        "is_paused": paused,
        "is_stale": False,
        "fileloc": f"/dags/{dag_id}.py",
        "bundle_name": "dags-folder",
        "max_active_tasks": 16,
        "max_active_runs": 16,
        "max_consecutive_failed_dag_runs": 0,
        "has_task_concurrency_limits": False,
    }
    columns = DagModel.__table__.c
    with engine.begin() as conn:
        conn.execute(insert(DagModel.__table__), [{k: v for k, v in row.items() if k in columns}])


@pytest.mark.parametrize("paused", [True, False])
def test_fetch_says_whether_the_dag_is_paused_without_another_query(airflow_db, schema, paused):
    _seed(airflow_db)
    _dag_row(airflow_db, "demo", paused)
    statements = _count_queries(airflow_db)
    result = _check(fetch_reliability("demo", NOW), schema)
    assert len(statements) <= 4
    assert result["window"]["paused"] is paused


def test_fetch_of_a_dag_without_a_dag_row_does_not_know_if_it_is_paused(airflow_db, schema):
    _seed(airflow_db)
    assert _check(fetch_reliability("demo", NOW), schema)["window"]["paused"] is None


def test_fetch_of_a_dag_without_runs(airflow_db, schema):
    _seed(airflow_db, runs=0)
    result = _check(fetch_reliability("demo", NOW), schema)
    assert result["window"]["runs"] == 0
    assert result["summary"]["reason"] == "no_runs"


# --- the endpoint ----------------------------------------------------------------------


def test_reliability_of_an_unknown_dag_is_404(monkeypatch):
    from fastapi import HTTPException

    from dagwick import api, reliability

    monkeypatch.setattr(api, "_dag_exists", lambda dag_id: False)
    monkeypatch.setattr(
        reliability, "fetch_reliability", lambda dag_id: pytest.fail("read an unknown DAG")
    )
    with pytest.raises(HTTPException) as caught:
        api.reliability("nope")
    assert caught.value.status_code == 404


def test_reliability_of_a_known_dag_is_returned(monkeypatch):
    from dagwick import api, reliability

    monkeypatch.setattr(api, "_dag_exists", lambda dag_id: True)
    monkeypatch.setattr(reliability, "fetch_reliability", lambda dag_id: {"window": {}})
    assert api.reliability("demo") == {"window": {}}


def test_a_failed_read_returns_a_reference_not_the_error(monkeypatch, caplog):
    from fastapi import HTTPException

    from dagwick import api, reliability

    def boom(dag_id):
        raise RuntimeError("secret connection string")

    monkeypatch.setattr(api, "_dag_exists", lambda dag_id: True)
    monkeypatch.setattr(reliability, "fetch_reliability", boom)
    with pytest.raises(HTTPException) as caught:
        api.reliability("demo")
    assert caught.value.status_code == 500
    assert "secret" not in caught.value.detail and "ref " in caught.value.detail


def test_totals_count_every_run_past_the_records(schema):
    # The records hold the newest runs; the totals count the whole window in SQL.
    runs = [_run(i, tasks_finished=2, tasks_retried=0) for i in range(3)]
    old_failure = _run(900, "failed")  # older than any record
    totals = WindowTotals(
        runs=1000,
        succeeded=850,
        failed=150,
        tasks_finished=2000,
        tasks_retried=100,
        quiet_days=7,
        failed_recently=0,
        last_success=runs[0],
        last_failure=old_failure,
        first_run_after=NOW - timedelta(days=29),
    )
    result = _check(summarise_reliability(runs, [], GRAPH, NOW, totals=totals), schema)
    assert (result["window"]["runs"], result["window"]["chart_runs"]) == (1000, 3)
    summary = result["summary"]
    assert (summary["succeeded"], summary["failed"], summary["success_rate"]) == (850, 150, 85.0)
    assert summary["retry_rate"] == 5.0
    assert summary["last_failure"]["run_id"] == "r900"
    assert result["level"]["level"] == "at_risk"  # 85 %: under 98, not under 80


def test_totals_counted_with_other_quiet_days_recount_the_recent_failures():
    runs = [_run(0), _run(30, "failed")]  # the failure ended about a day and a half ago
    totals = WindowTotals(
        runs=2,
        succeeded=1,
        failed=1,
        tasks_finished=0,
        tasks_retried=0,
        quiet_days=7,
        failed_recently=99,
    )
    result = summarise_reliability(runs, [], GRAPH, NOW, {"quiet_days": 1}, totals=totals)
    assert result["summary"]["failed_recently"] == 0  # none in the last day
    assert result["summary"]["failed"] == 1  # the other counts still come from the totals
