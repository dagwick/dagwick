"""The critical path of a typical run (#170): ``dagwick.reliability.critical_path``.

Timelines are seconds after T0, as in test_reliability.py. Two scenarios, a 5-task and
a 60-task DAG, are also the UI's fixtures (ui/src/reliability/fixtures/): regenerate
them after an intended change with ``DAGWICK_UPDATE_GOLDEN=1 uv run pytest
tests/test_critical_path.py``.
"""

from __future__ import annotations

import json
import os
import random
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path

import pytest
from conftest import DagSerialization, probe

from dagwick.reliability import (
    Graph,
    Run,
    Try,
    chains,
    critical_path,
    path_of,
    representative_run,
    run_paths,
    task_graph,
    time_lost,
)

HERE = Path(__file__).parent
FIXTURES = HERE.parent / "ui" / "src" / "reliability" / "fixtures"
T0 = datetime(2026, 11, 30, 6, tzinfo=timezone.utc)
NOW = T0 + timedelta(days=1)


def at(seconds):
    return None if seconds is None else T0 + timedelta(seconds=seconds)


def ran(task_id, start, end, *, run="r1", n=1, state="success", waited=0.0, **kw):
    """A try that ran from ``start`` to ``end``, ready ``waited`` seconds before it."""
    return Try(
        run_id=run,
        task_id=task_id,
        try_number=n,
        state=state,
        scheduled=at(start - waited),
        queued=at(start - waited),
        start=at(start),
        end=at(end),
        **kw,
    )


def a_run(run_id="r1", end=600, start=0, state="success", **kw):
    return Run(run_id, state, at(start), at(end), **kw)


def graph(**upstream):
    """Graph(task=[its upstream tasks], ...)."""
    return Graph({task: frozenset(ups) for task, ups in upstream.items()})


def path(tries, dag):
    """The critical path of run r1."""
    return path_of(chains(tries, [a_run()]), dag)


@pytest.fixture(scope="module")
def schema():
    import jsonschema  # installed with Airflow in the dev environment

    document = json.loads((HERE / "schemas" / "reliability.json").read_text(encoding="utf-8"))
    validator = jsonschema.validators.validator_for(document)
    return validator(document)


# --- the walk -----------------------------------------------------------------------


def test_a_linear_chain_is_the_whole_path():
    tries = [ran("extract", 0, 10), ran("transform", 11, 30), ran("load", 31, 40)]
    dag = graph(extract=[], transform=["extract"], load=["transform"])
    assert path(tries, dag) == ["extract", "transform", "load"]


def test_a_diamond_follows_the_branch_that_finished_last():
    tries = [
        ran("extract", 0, 10),
        ran("orders", 11, 50),
        ran("customers", 11, 30),
        ran("load", 51, 60),
    ]
    dag = graph(extract=[], orders=["extract"], customers=["extract"], load=["orders", "customers"])
    assert path(tries, dag) == ["extract", "orders", "load"]


def test_a_fan_out_with_one_slow_branch():
    parts = [f"part_{i}" for i in range(6)]
    tries = [ran("extract", 0, 10), ran("load", 141, 150)]
    tries += [ran(p, 11, 140 if p == "part_3" else 20 + i) for i, p in enumerate(parts)]
    dag = graph(extract=[], load=parts, **{p: ["extract"] for p in parts})
    assert path(tries, dag) == ["extract", "part_3", "load"]


def test_a_tie_goes_to_the_longer_running_task():
    tries = [ran("quick", 25, 30), ran("long", 5, 30), ran("load", 31, 40)]
    dag = graph(quick=[], long=[], load=["quick", "long"])
    assert path(tries, dag) == ["long", "load"]


def test_a_mapped_task_is_one_node_from_its_first_start_to_its_last_end():
    tries = [ran("extract", 0, 10), ran("other", 11, 50), ran("load", 61, 70)]
    tries += [ran("split", 11 + i, 20 + 10 * i, map_index=i) for i in range(5)]  # last ends at 60
    dag = graph(extract=[], other=["extract"], split=["extract"], load=["other", "split"])
    assert path(tries, dag) == ["extract", "split", "load"]
    (row,) = [r for r in _rows(tries, dag) if r["task_id"] == "split"]
    assert (row["start"], row["end"], row["mapped"], row["map_index"]) == (11.0, 60.0, 5, 4)


def test_an_upstream_that_ended_after_the_task_started_did_not_hold_it_up():
    # trigger_rule="one_success": load starts once "fast" is done, "slow" ends later.
    tries = [ran("fast", 0, 10), ran("slow", 0, 50), ran("load", 11, 60)]
    assert path(tries, graph(fast=[], slow=[], load=["fast", "slow"])) == ["fast", "load"]


def test_skipped_tasks_and_branches_not_taken_are_left_out():
    tries = [
        ran("branch", 0, 5),
        ran("taken", 6, 20),
        ran("not_taken", 6, 6, state="skipped"),
        ran("join", 21, 30),
    ]
    dag = graph(branch=[], taken=["branch"], not_taken=["branch"], join=["taken", "not_taken"])
    assert path(tries, dag) == ["branch", "taken", "join"]
    assert "not_taken" not in {r["task_id"] for r in _rows(tries, dag)}


def test_a_teardown_that_runs_after_the_last_task_counts():
    tries = [ran("create_cluster", 0, 10), ran("work", 11, 40), ran("delete_cluster", 41, 55)]
    dag = Graph(
        graph(create_cluster=[], work=["create_cluster"], delete_cluster=["work"]).upstream,
        setup=frozenset({"create_cluster"}),
        teardown=frozenset({"delete_cluster"}),
    )
    assert path(tries, dag) == ["create_cluster", "work", "delete_cluster"]
    tags = {r["task_id"]: (r["setup"], r["teardown"]) for r in _rows(tries, dag)}
    assert tags == {
        "create_cluster": (True, False),
        "work": (False, False),
        "delete_cluster": (False, True),
    }


def test_each_run_uses_the_graph_of_its_dag_version():
    # v1: load waited on "legacy"; v2 rewired it to "orders". The same tries walk
    # differently depending on the graph of the version the run used.
    tries = [ran("orders", 0, 50), ran("legacy", 0, 30), ran("load", 51, 60)]
    old = graph(orders=[], legacy=[], load=["legacy"])
    new = graph(orders=[], legacy=[], load=["orders"])
    runs = [a_run(version="v1")]
    assert run_paths(runs, tries, new, {"v1": old}) == {"r1": ["legacy", "load"]}
    assert run_paths(runs, tries, new, {"v2": old}) == {"r1": ["orders", "load"]}


# --- the run shown --------------------------------------------------------------------


def test_the_typical_run_is_the_recent_success_closest_to_the_median():
    runs = [
        a_run("fast", end=100),
        a_run("typical", end=200),
        a_run("slow", end=900),
        a_run("failed", end=210, state="failed"),
        a_run("old", start=-10 * 86400, end=-10 * 86400 + 200),
    ]
    assert representative_run(runs, NOW) == (runs[1], False)


def test_on_a_tie_the_newest_run_is_shown():
    runs = [a_run("older", start=-50, end=150), a_run("newer", end=200)]
    assert representative_run(runs, NOW)[0].run_id == "newer"


def test_without_a_recent_success_the_run_comes_from_the_whole_window():
    runs = [a_run("old", start=-10 * 86400, end=-10 * 86400 + 200), a_run("failed", state="failed")]
    assert representative_run(runs, NOW) == (runs[0], True)


def test_no_successful_run_has_a_reason(schema):
    lost = critical_path([a_run(state="failed")], [ran("load", 0, 10)], graph(load=[]), NOW)
    assert lost["reason"] == "no_successful_runs"
    assert lost["tasks"] == [] and lost["takeaway"] is None
    schema.validate({"critical_path": lost})


# --- across runs: share on the path and slack ----------------------------------------


def _runs_where(slow_branch):
    """Runs of extract -> [orders, customers] -> load; ``slow_branch`` says which branch
    finished last in each run. orders starts first, so it is always the longest task.
    Each run is half a second longer than the one before."""
    runs, tries = [], []
    for i, slow in enumerate(slow_branch):
        run = f"r{i}"
        runs.append(a_run(run, end=70 + i / 2))
        tries += [ran("extract", 0, 10, run=run), ran("load", 61, 70, run=run)]
        tries += [
            ran("orders", 11, 60 if slow == "orders" else 50, run=run),
            ran("customers", 30, 60 if slow == "customers" else 45, run=run),
        ]
    dag = graph(extract=[], orders=["extract"], customers=["extract"], load=["orders", "customers"])
    return runs, tries, dag


def test_share_of_runs_on_the_path_marks_tasks_critical_from_half_of_them():
    runs, tries, dag = _runs_where(["orders", "customers", "customers", "orders"])
    rows = {r["task_id"]: r for r in critical_path(runs, tries, dag, NOW)["tasks"]}
    assert rows["orders"]["on_path_pct"] == rows["customers"]["on_path_pct"] == 50.0
    assert rows["extract"]["on_path_pct"] == 100.0
    # The run shown took one branch; the other is still critical in half the runs.
    assert rows["orders"]["critical"] and rows["customers"]["critical"]
    assert rows["orders"]["on_path"] != rows["customers"]["on_path"]

    runs, tries, dag = _runs_where(["orders", "customers", "customers", "customers"])
    rows = {r["task_id"]: r for r in critical_path(runs, tries, dag, NOW)["tasks"]}
    assert rows["orders"]["on_path_pct"] == 25.0
    assert rows["orders"]["critical"] is False


def test_slack_is_how_much_later_a_task_could_have_finished():
    runs, tries, dag = _runs_where(["orders"])
    rows = {r["task_id"]: r for r in critical_path(runs, tries, dag, NOW)["tasks"]}
    assert rows["customers"]["slack"] == 15.0  # ended at 45, orders held load up until 60
    assert [rows[t]["slack"] for t in ("extract", "orders", "load")] == [None, None, None]


def test_a_task_that_holds_nothing_up_has_slack_until_the_run_ends():
    tries = [ran("extract", 0, 10), ran("load", 11, 60), ran("audit", 11, 20)]
    dag = graph(extract=[], load=["extract"], audit=["extract"])
    rows = {r["task_id"]: r for r in _rows(tries, dag)}
    assert rows["audit"]["slack"] == 40.0


# --- the takeaway -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slow_branch", "kind", "text"),
    [
        (
            ["orders"],
            "longest_on_path",
            "`orders` is 70 % of the run and on the critical path.",
        ),
        (
            ["customers"],
            "longest_off_path",
            "`orders` is the longest task but off the critical path: optimising it saves 0 s.",
        ),
        (
            ["customers", "customers", "orders"],
            "longest_sometimes_on_path",
            "`orders` is the longest task, on the critical path in 33.3 % of runs.",
        ),
    ],
)
def test_the_takeaway_says_whether_the_longest_task_matters(slow_branch, kind, text):
    runs, tries, dag = _runs_where(slow_branch)
    takeaway = critical_path(runs, tries, dag, NOW)["takeaway"]
    assert (takeaway["kind"], takeaway["text"]) == (kind, text)


# --- one row of the chart -----------------------------------------------------------


def _rows(tries, dag, runs=None):
    return critical_path(runs or [a_run()], tries, dag, NOW)["tasks"]


def test_a_row_has_its_wait_its_failed_tries_and_where_it_waited_on_a_trigger():
    tries = [
        ran("fetch", 2, 10, state="failed", waited=2),  # waited 2 s, failed
        ran("fetch", 20, 30, n=2),  # retried after retry_delay
        # Deferred at 31, its trigger fired at 50 (scheduled and queued set again then).
        Try("r1", "nap", 1, "success", at(31), at(55), at(50), at(50)),
        # A sensor in reschedule mode: first poke at 31, last poke from 58 to 59.
        ran("wait", 58, 59, rescheduled=True, first_poke=at(31)),
    ]
    rows = {r["task_id"]: r for r in _rows(tries, graph(fetch=[], nap=[], wait=[]))}
    fetch, nap, wait = rows["fetch"], rows["nap"], rows["wait"]
    assert (fetch["start"], fetch["end"], fetch["waiting"], fetch["tries"]) == (2.0, 30.0, 2.0, 2)
    assert fetch["failed"] == [[2.0, 10.0]]
    assert fetch["between_tries"] == [[10.0, 20.0]]  # retry_delay, drawn as waiting
    assert (nap["gaps"], nap["waiting"]) == ([[31.0, 50.0]], None)
    assert (wait["start"], wait["gaps"], wait["waiting"]) == (31.0, [[31.0, 58.0]], None)


# --- reading the graph ----------------------------------------------------------------


def test_task_graph_reads_dependencies_groups_and_setup_tasks():
    from airflow.providers.standard.operators.empty import EmptyOperator
    from airflow.sdk import DAG, TaskGroup, setup, task, teardown

    with DAG("graph", schedule=None, start_date=T0) as dag:

        @setup
        def create_cluster():
            return 1

        @teardown
        def delete_cluster():
            return 1

        @task
        def split(x):
            return x

        create = create_cluster()
        with TaskGroup("transform"):
            orders = EmptyOperator(task_id="orders")
            with TaskGroup("inner"):
                deep = EmptyOperator(task_id="deep")
        with TaskGroup("flat", prefix_group_id=False):
            flat = EmptyOperator(task_id="flat_task")
        parts = split.expand(x=[1, 2])
        delete = delete_cluster()
        create >> orders >> deep >> flat >> parts >> delete
        create >> delete

    found = task_graph(json.loads(json.dumps(DagSerialization.to_dict(dag), default=str)))
    assert found.upstream == {
        "create_cluster": frozenset(),
        "transform.orders": frozenset({"create_cluster"}),
        "transform.inner.deep": frozenset({"transform.orders"}),
        "flat_task": frozenset({"transform.inner.deep"}),
        "split": frozenset({"flat_task"}),
        "delete_cluster": frozenset({"split", "create_cluster"}),
    }
    assert found.groups == {
        "transform.orders": "transform",
        "transform.inner.deep": "transform.inner",
        "flat_task": "flat",
    }
    assert (found.setup, found.teardown) == ({"create_cluster"}, {"delete_cluster"})


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"dag": []},
        {
            "dag": {
                "tasks": [None, {"task_id": 3}],
                "task_group": {"children": {"x": ["taskgroup"]}},
            }
        },
    ],
)
def test_task_graph_ignores_what_it_cannot_read(data):
    assert task_graph(data) == Graph()


def test_task_graph_skips_entries_it_cannot_read():
    tasks = [
        {"__var": {"task_id": "a", "downstream_task_ids": ["b", 7]}},
        {"__var": {"task_id": "b"}},
    ]
    nameless = ["taskgroup", {"children": {"c": ["operator", "b"]}}]
    found = task_graph({"dag": {"tasks": tasks, "task_group": {"children": {"x": nameless}}}})
    assert found == Graph({"a": frozenset(), "b": frozenset({"a"})})
    assert task_graph({"dag": {"tasks": tasks, "task_group": None}}).upstream == found.upstream


def test_a_run_without_tries_has_no_path():
    assert path_of({}, Graph()) == []


# --- real runs ---------------------------------------------------------------------------


def test_real_runs_the_longest_task_off_the_critical_path(schema):
    rows = probe("probe_168_chain")
    dag = graph(
        extract=[],
        side_long=["extract"],
        pooled_0=["extract"],
        pooled_1=["extract"],
        pooled_2=["extract"],
        load=["pooled_0", "pooled_1", "pooled_2"],
    )
    found = critical_path(rows.runs, rows.tries, dag, rows.runs[-1].end)
    schema.validate({"critical_path": found})
    assert found["path"] == ["extract", "pooled_2", "load"]
    assert found["takeaway"]["text"] == (
        "`side_long` is the longest task but off the critical path: optimising it saves 0 s."
    )
    by_task = {r["task_id"]: r for r in found["tasks"]}
    assert by_task["pooled_2"]["waiting"] == 27.5  # held by the 1-slot pool
    assert by_task["load"]["failed"] == [[37.2, 40.4]]
    assert by_task["side_long"]["slack"] == 29.7
    assert run_paths(rows.runs, rows.tries, dag) == rows.paths  # what #168's probe used


def test_real_runs_sensors_and_deferred_tasks_are_one_bar_with_their_gaps():
    rows = probe("probe_168")
    found = critical_path(rows.runs, rows.tries, graph(), rows.runs[-1].end)
    by_task = {r["task_id"]: r for r in found["tasks"]}
    # The sensor's row in Airflow holds its last poke (17.1 s to 18.3 s); its first was at 4.2 s.
    assert (by_task["resched"]["start"], by_task["resched"]["end"]) == (4.2, 18.3)
    assert by_task["resched"]["gaps"] == [[4.2, 17.1]]
    # Both tries deferred; the time on their triggers is drawn lighter.
    assert by_task["deferred_flaky"]["gaps"] == [[2.9, 14.0], [20.1, 32.1]]
    assert by_task["deferred_flaky"]["failed"] == [[2.9, 16.3]]


# --- the UI's fixtures, and random runs ----------------------------------------------


def _five_tasks():
    """extract -> [transform_orders, enrich_geo] -> load -> notify, three runs.

    transform_orders waits in a pool and fails its first try, so it finishes last
    even though enrich_geo runs longer: enrich_geo is the longest task, off the path.
    """
    runs, tries = [], []
    for i, stretch in enumerate((0, -12, 38)):  # 262 s, 250 s and 300 s runs
        run = f"scheduled__2026-11-30T0{i}:00:00+00:00"
        runs.append(a_run(run, end=262 + stretch, start=0))
        tries += [
            ran("extract", 2, 40, run=run, waited=2),
            ran("transform_orders", 71, 90, run=run, state="failed", waited=30),
            ran("transform_orders", 102, 200 + stretch, run=run, n=2, waited=2),
            ran("enrich_geo", 43, 183 + min(stretch, 0), run=run, waited=2),
            ran("load", 203 + stretch, 250 + stretch, run=run, waited=2),
            ran("notify", 253 + stretch, 258 + stretch, run=run, waited=2),
        ]
    dag = graph(
        extract=[],
        transform_orders=["extract"],
        enrich_geo=["extract"],
        load=["transform_orders", "enrich_geo"],
        notify=["load"],
    )
    return runs, tries, dag


def _sixty_tasks():
    """A setup task, three task groups in a chain (26 tasks), a teardown, and 32
    tasks in parallel: one long, one mapped x10, one deferrable, one sensor in
    reschedule mode. The chain is the critical path; the rest has slack."""
    rng = random.Random(170)
    runs, tries, upstream = [], [], {}
    groups = {}
    chain = ["create_cluster"]
    for group, steps in (("ingest", 8), ("transform", 10), ("publish", 8)):
        for step in range(1, steps + 1):
            task_id = f"{group}.step_{step:02d}"
            groups[task_id] = group
            chain.append(task_id)
    chain.append("delete_cluster")
    for prev, task_id in pairwise(chain):
        upstream[task_id] = {prev}
    upstream["create_cluster"] = set()
    side = [f"side_{i:02d}" for i in range(29)] + ["report_backfill", "fan_out", "wait_partner"]
    for task_id in side:
        upstream[task_id] = {rng.choice(chain[1:9])}
        upstream["delete_cluster"].add(task_id)
    for i, stretch in enumerate((0, 25, -15)):
        run = f"scheduled__2026-11-30T1{i}:00:00+00:00"
        clock, ends = 0.0, {}
        for task_id in chain:
            start = clock + 1
            waited = 1.0
            if task_id == "transform.step_06":
                waited += 20 + stretch  # held by a pool
                start += 20 + stretch
            length = 9.0 if task_id.startswith("transform") else 6.0
            if task_id == "transform.step_03":
                tries.append(ran(task_id, start, start + 4, run=run, state="failed", waited=1))
                start += 9  # retry_delay
                tries.append(ran(task_id, start, start + length, run=run, n=2, waited=1))
            elif task_id == "publish.step_02":
                fired = start + 12  # deferred, waiting on its trigger
                deferred = Try(
                    run, task_id, 1, "success", at(start), at(fired + 3), at(fired), at(fired)
                )
                tries.append(deferred)
                start, length = fired, 3
            else:
                tries.append(ran(task_id, start, start + length, run=run, waited=waited))
            clock = start + length
            ends[task_id] = clock
        for task_id in side:
            (up,) = upstream[task_id]
            begin = ends[up] + 1
            if task_id == "fan_out":
                tries += [
                    ran(task_id, begin + j, begin + 5 + 2 * j, run=run, map_index=j, waited=1)
                    for j in range(10)
                ]
            elif task_id == "wait_partner":
                tries.append(
                    ran(
                        task_id,
                        begin + 40,
                        begin + 41,
                        run=run,
                        rescheduled=True,
                        first_poke=at(begin),
                    )
                )
            elif task_id == "report_backfill":
                tries.append(ran(task_id, begin, begin + 120, run=run, waited=1))
            else:
                tries.append(ran(task_id, begin, begin + rng.uniform(3, 30), run=run, waited=1))
        runs.append(a_run(run, end=clock + 2))
    dag = Graph(
        {t: frozenset(u) for t, u in upstream.items()},
        groups,
        frozenset({"create_cluster"}),
        frozenset({"delete_cluster"}),
    )
    return runs, tries, dag


@pytest.mark.parametrize(("name", "scenario"), [("5", _five_tasks), ("60", _sixty_tasks)])
def test_the_ui_fixtures_are_what_the_backend_returns(name, scenario, schema):
    runs, tries, dag = scenario()
    found = critical_path(runs, tries, dag, NOW)
    schema.validate({"critical_path": found})
    assert len(found["tasks"]) == int(name)
    text = json.dumps(found, indent=2) + "\n"
    fixture = FIXTURES / f"critical-path-{name}.json"
    if os.environ.get("DAGWICK_UPDATE_GOLDEN"):
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text(text, encoding="utf-8")
    assert text == fixture.read_text(encoding="utf-8")


def test_the_five_task_fixture_reads_as_the_issue_describes():
    runs, tries, dag = _five_tasks()
    found = critical_path(runs, tries, dag, NOW)
    assert found["path"] == ["extract", "transform_orders", "load", "notify"]
    assert found["duration_seconds"] == 262.0  # the median of 250, 262 and 300 s
    assert found["takeaway"]["kind"] == "longest_off_path"
    rows = {r["task_id"]: r for r in found["tasks"]}
    assert rows["enrich_geo"]["slack"] == 17.0
    assert rows["transform_orders"]["waiting"] == 30.0
    lost = time_lost(runs, tries, run_paths(runs, tries, dag))
    assert lost["top_tasks"][0]["task_id"] == "transform_orders"


def _random_dag(rng):
    task_ids = [f"t{i}" for i in range(rng.randint(1, 8))]
    upstream = {
        t: frozenset(rng.sample(task_ids[:i], k=min(i, rng.randint(0, 2))))
        for i, t in enumerate(task_ids)
    }
    runs, tries = [], []
    for r in range(rng.randint(0, 4)):
        run = f"r{r}"
        runs.append(
            Run(run, rng.choice(["success", "success", "failed"]), at(0), at(rng.uniform(50, 900)))
        )
        ends = {}
        for t in task_ids:
            ready = max((ends[u] for u in upstream[t] if u in ends), default=0.0)
            for m in rng.choice([[-1], [0, 1, 2]]):
                start = ready + rng.uniform(-2, 20)
                for n in range(1, rng.randint(1, 3) + 1):
                    end = start + rng.uniform(0, 60)
                    later = rng.random() < 0.15
                    tries.append(
                        Try(
                            run,
                            t,
                            n,
                            rng.choice(["success", "failed", "skipped"]),
                            at(start),
                            at(end),
                            at(start + (10 if later else -rng.uniform(0, 5))),
                            at(start - rng.uniform(0, 9)),
                            m,
                            rescheduled=rng.random() < 0.1,
                            first_poke=at(start - 30) if rng.random() < 0.1 else None,
                        )
                    )
                    start = end + rng.uniform(0, 10)
                ends[t] = max(ends.get(t, 0.0), start)
    return runs, tries, Graph(upstream)


def test_random_runs_give_a_valid_section(schema):
    rng = random.Random(170)
    for _ in range(300):
        runs, tries, dag = _random_dag(rng)
        found = critical_path(runs, tries, dag, NOW)
        schema.validate({"critical_path": found})
        rows = {r["task_id"]: r for r in found["tasks"]}
        assert all(rows[t]["on_path"] for t in found["path"])
        assert all(r["slack"] is None or r["slack"] >= 0 for r in rows.values())
        assert [r["start"] for r in found["tasks"]] == sorted(r["start"] for r in found["tasks"])
