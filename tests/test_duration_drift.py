"""Duration drift (#171): ``dagwick.reliability.duration_drift``.

Each scenario builds runs of a small DAG whose tasks run one after another, with a
long task off the critical path beside them:

    extract >> transform >> load, report >> load   (report is shorter than the chain)
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from dagwick.reliability import (
    MIN_RUNS_FOR_TREND,
    Graph,
    Run,
    Try,
    _by_run,
    chains,
    change_point,
    duration_drift,
    run_components,
    summarise_reliability,
)

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
DAG = Graph(
    {
        "extract": frozenset(),
        "transform": frozenset({"extract"}),
        "report": frozenset(),
        "load": frozenset({"transform", "report"}),
    }
)


def build(run_id, start, *, transform=20.0, wait=0.0, retry=0.0, report=15.0, state="success"):
    """One run of DAG and its tries: 1 s before extract (10 s), ``transform`` seconds of
    transform after ``wait`` seconds in the queue (or, with ``retry``, a failed try and
    its retry_delay: ``retry`` seconds from its first start to its final one), load
    (5 s), 1 s before the run ends. ``report`` runs beside them from 1 s."""
    tries = []

    def add(task_id, begin, secs, *, waited=0.0, n=1, state="success"):
        ready = start + timedelta(seconds=begin)
        go = ready + timedelta(seconds=waited)
        tries.append(
            Try(
                run_id,
                task_id,
                n,
                state,
                go,
                go + timedelta(seconds=secs),
                ready,
                ready,
                max_tries=1,
            )
        )
        return begin + waited + secs

    t = add("extract", 1, 10)
    add("report", 1, report)
    if retry:
        add("transform", t, 2, n=1, state="failed")
        t = add("transform", t + retry, transform, n=2)
    else:
        t = add("transform", t, transform, waited=wait)
    t = add("load", t, 5)
    run = Run(run_id, state, start, start + timedelta(seconds=t + 1))
    return run, tries


def history(prior, recent, *, days=True):
    """Runs from ``prior`` and ``recent`` (lists of build() keyword dicts): by default
    the prior ones a day apart before the last week, the recent ones in the last week."""
    runs, tries = [], []
    for i, kw in enumerate(prior):
        first = NOW - timedelta(days=8 + i) if days else NOW - timedelta(hours=10 + i)
        run, ts = build(f"prior_{i}", first, **kw)
        runs.append(run)
        tries += ts
    for i, kw in enumerate(recent):
        run, ts = build(
            f"recent_{i}",
            NOW - timedelta(days=1 + i) if days else NOW - timedelta(hours=1 + i),
            **kw,
        )
        runs.append(run)
        tries += ts
    return runs, tries


def drift(runs, tries):
    return duration_drift(runs, tries, DAG, NOW)


def adds_up(result):
    return round(sum(r["seconds"] for r in result["rows"]), 1) == result["change_seconds"]


def test_one_task_regressed():
    runs, tries = history([{}] * 5, [{"transform": 50}] * 4)
    result = drift(runs, tries)
    assert result["reason"] is None
    assert result["periods"]["kind"] == "days"
    assert result["periods"]["prior"]["typical_seconds"] == 37.0
    assert result["periods"]["recent"]["typical_seconds"] == 67.0
    assert result["change_seconds"] == 30.0
    assert result["change_pct"] == 81.1
    assert not result["stable"]
    assert result["rows"] == [
        {
            "kind": "task",
            "task_id": "transform",
            "seconds": 30.0,
            "prior_seconds": 20.0,
            "recent_seconds": 50.0,
        }
    ]
    assert result["takeaway"]["text"] == "`transform` accounts for the whole slowdown."
    assert adds_up(result)


def test_queue_wait_grew():
    runs, tries = history([{}] * 5, [{"wait": 30, "transform": 35}] * 4)
    result = drift(runs, tries)
    assert [(r["kind"], r["task_id"], r["seconds"]) for r in result["rows"]] == [
        ("waiting", None, 30.0),
        ("task", "transform", 15.0),
    ]
    assert result["takeaway"] == {
        "kind": "waiting",
        "task_id": None,
        "text": "67 % of the slowdown is time waiting in the queue.",
    }


def test_half_of_it_waiting():
    runs, tries = history([{}] * 5, [{"wait": 16, "transform": 34}] * 4)
    result = drift(runs, tries)
    assert result["change_seconds"] == 30.0  # 16 s waiting, 14 s transform
    assert result["takeaway"]["text"] == "Half of the slowdown is time waiting in the queue."


def test_an_off_path_task_that_got_slower_contributes_nothing():
    # report takes three times as long but still finishes before transform: the run
    # takes exactly as long, and report has no row.
    runs, tries = history([{"transform": 40}] * 5, [{"transform": 40, "report": 45}] * 4)
    result = drift(runs, tries)
    assert result["change_seconds"] == 0.0
    assert result["rows"] == []
    assert result["stable"]
    assert result["takeaway"] is None


def test_retries_on_the_path_are_their_own_contributor():
    runs, tries = history([{}] * 5, [{"retry": 30}] * 4)
    result = drift(runs, tries)
    assert result["rows"][0] == {
        "kind": "retries",
        "task_id": "transform",
        "seconds": 30.0,
        "prior_seconds": 0.0,
        "recent_seconds": 30.0,
    }
    assert result["takeaway"]["text"] == "Retries on `transform` account for the whole slowdown."


def test_speedup():
    runs, tries = history([{"transform": 80}] * 5, [{}] * 4)
    result = drift(runs, tries)
    assert result["change_seconds"] == -60.0
    assert result["rows"][0]["seconds"] == -60.0
    assert result["takeaway"]["text"] == "`transform` accounts for the whole speed-up."


def test_spread_out_change():
    chain = [f"t{i}" for i in range(6)]
    dag = Graph({t: frozenset({chain[i - 1]} if i else ()) for i, t in enumerate(chain)})

    def run(run_id, start, extra):
        tries, t = [], 0.0
        for i, task_id in enumerate(chain):
            secs = 10 + (extra if i < 5 else 0)
            begin = start + timedelta(seconds=t)
            tries.append(Try(run_id, task_id, 1, "success", begin, begin + timedelta(seconds=secs)))
            t += secs
        return Run(run_id, "success", start, start + timedelta(seconds=t)), tries

    made = [run(f"p{i}", NOW - timedelta(days=9 + i), 0) for i in range(4)]
    made += [run(f"r{i}", NOW - timedelta(days=1 + i), 6) for i in range(4)]
    runs = [r for r, _ in made]
    tries = [t for _, ts in made for t in ts]
    result = duration_drift(runs, tries, dag, NOW)
    assert result["change_seconds"] == 30.0
    # Three rows of 6 s, then the other two tasks summed.
    assert [r["kind"] for r in result["rows"]] == ["task", "task", "task", "others"]
    assert result["rows"][-1] == {"kind": "others", "task_id": None, "seconds": 12.0, "count": 2}
    assert result["takeaway"] == {
        "kind": "spread",
        "task_id": None,
        "text": "No single task: the slowdown is spread across 5 tasks.",
    }
    assert adds_up(result)


def test_not_enough_runs():
    runs, tries = history([{}] * 2, [{}] * 2)
    assert drift(runs, tries)["reason"] == "not_enough_runs"
    assert drift([], [])["reason"] == "no_runs"


def test_failed_runs_are_not_typical():
    runs, tries = history([{}] * 5, [{}] * 3 + [{"transform": 500, "state": "failed"}] * 3)
    result = drift(runs, tries)
    assert result["periods"]["recent"]["runs"] == 3
    assert result["change_seconds"] == 0.0


def test_stable():
    runs, tries = history([{"transform": 100}] * 5, [{"transform": 103}] * 4)
    result = drift(runs, tries)
    assert result["stable"]
    assert result["change_pct"] == 2.6
    assert result["takeaway"] is None
    assert result["rows"][0]["seconds"] == 3.0  # still there for the tooltip


def test_a_small_change_on_a_short_run_is_not_stable():
    runs, tries = history([{"transform": 10}] * 5, [{"transform": 25}] * 4)
    assert not drift(runs, tries)["stable"]  # +15 s, but +56 %


def test_a_busy_dag_compares_older_and_newer_runs():
    # Every run is in the last week (hourly), so there is no prior week to compare
    # with: the runs with tries are split in two halves instead.
    runs, tries = history([{}] * 4, [{"transform": 40}] * 3, days=False)
    result = drift(runs, tries)
    periods = result["periods"]
    assert periods["kind"] == "runs"
    assert (periods["prior"]["runs"], periods["recent"]["runs"]) == (4, 3)
    assert result["change_seconds"] == 20.0
    assert result["change_point"] is None  # needs days


def test_runs_without_tries_count_in_the_header_but_not_the_rows():
    runs, tries = history([{}] * 5 + [{"transform": 80}] * 5, [{"transform": 50}] * 4)
    kept = {f"prior_{i}" for i in range(5)} | {
        r.run_id for r in runs if r.run_id.startswith("recent")
    }
    result = drift(runs, [t for t in tries if t.run_id in kept])
    assert result["periods"]["prior"] == {
        **result["periods"]["prior"],
        "runs": 10,
        "detail_runs": 5,
    }
    assert result["change_seconds"] == 0.0  # typical prior run: 37 s and 97 s, median 67 s
    assert result["rows"][-1]["kind"] == "unattributed"
    assert adds_up(result)


def test_change_point():
    runs = []
    for day in range(30):
        start = NOW - timedelta(days=30 - day, hours=1)
        took = 100 if day < 26 else 160
        runs.append(Run(f"d{day}", "success", start, start + timedelta(seconds=took)))
    found = change_point(runs, 60.0)
    first_slow = runs[26].end.date().isoformat()
    assert found == {"date": first_slow, "explains_pct": 100}
    assert change_point(runs, 200.0) is None  # explains too little of the change
    assert change_point(runs[:3], 60.0) is None  # too few days


def test_the_change_point_is_in_the_response():
    runs, tries = history([{}] * 5, [{"transform": 50}] * 4)
    assert drift(runs, tries)["change_point"] == {
        "date": (NOW - timedelta(days=4)).date().isoformat(),
        "explains_pct": 100,
    }


def test_a_runs_parts_add_up_to_its_duration():
    run, tries = build("r", NOW, transform=33, wait=7)
    parts = run_components(run, _by_run(chains(tries, [run]))["r"], DAG)
    assert parts == {
        ("gaps", None): 2.0,
        ("task", "extract"): 10.0,
        ("waiting", None): 7.0,
        ("task", "transform"): 33.0,
        ("task", "load"): 5.0,
    }
    assert sum(parts.values()) == (run.end - run.start).total_seconds()


@pytest.mark.parametrize("seed", range(40))
def test_the_rows_always_add_up_to_the_change(seed):
    rng = random.Random(seed)

    def some():
        return {
            "transform": rng.uniform(1, 120),
            "wait": rng.choice([0, rng.uniform(0, 60)]),
            "retry": rng.choice([0, 0, rng.uniform(5, 90)]),
            "report": rng.uniform(1, 200),
        }

    prior = [some() for _ in range(rng.randint(MIN_RUNS_FOR_TREND, 12))]
    recent = [some() for _ in range(rng.randint(MIN_RUNS_FOR_TREND, 12))]
    runs, tries = history(prior, recent, days=rng.random() < 0.5)
    by_run = _by_run(chains(tries, runs))
    for run in runs:
        parts = run_components(run, by_run[run.run_id], DAG)
        assert sum(parts.values()) == pytest.approx((run.end - run.start).total_seconds())
    result = drift(runs, tries)
    assert result["reason"] is None
    assert len([r for r in result["rows"] if r["kind"] not in ("others", "unattributed")]) <= 3
    assert sum(r["seconds"] for r in result["rows"]) == pytest.approx(
        result["change_seconds"], abs=0.11
    )


def test_drift_is_in_the_response():
    runs, tries = history([{}] * 5, [{"transform": 50}] * 4)
    result = summarise_reliability(runs, tries, DAG, NOW)
    assert result["drift"]["change_seconds"] == 30.0


@pytest.fixture(scope="module")
def schema():
    import json
    from pathlib import Path

    import jsonschema  # installed with Airflow in the dev environment

    path = Path(__file__).parent / "schemas" / "reliability.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    return jsonschema.validators.validator_for(document)(document)


@pytest.mark.parametrize("seed", range(10))
def test_every_result_matches_the_schema(schema, seed):
    rng = random.Random(seed)
    prior = [{"transform": rng.uniform(1, 90), "wait": rng.uniform(0, 9)} for _ in range(seed)]
    recent = [{"transform": rng.uniform(1, 90), "retry": rng.choice([0, 20])} for _ in range(4)]
    runs, tries = history(prior, recent, days=seed % 2 == 0)
    schema.validate({"drift": drift(runs, tries)})
    schema.validate({"drift": drift([], [])})


def _spread():
    chain = [f"t{i}" for i in range(6)]
    dag = Graph({t: frozenset({chain[i - 1]} if i else ()) for i, t in enumerate(chain)})
    runs, tries = [], []
    for name, days, extra in [(f"p{i}", 9 + i, 0) for i in range(4)] + [
        (f"r{i}", 1 + i, 6) for i in range(4)
    ]:
        start, t = NOW - timedelta(days=days), 0.0
        for i, task_id in enumerate(chain):
            secs = 10 + (extra if i < 5 else 0)
            begin = start + timedelta(seconds=t)
            tries.append(Try(name, task_id, 1, "success", begin, begin + timedelta(seconds=secs)))
            t += secs
        runs.append(Run(name, "success", start, start + timedelta(seconds=t)))
    return duration_drift(runs, tries, dag, NOW)


# The UI's fixtures (ui/src/reliability/fixtures/drift.json): what the backend returns
# for each state the section draws. Regenerate after an intended change with
# ``DAGWICK_UPDATE_GOLDEN=1 uv run pytest tests/test_duration_drift.py``.
UI_SCENARIOS = {
    "regressed": lambda: drift(*history([{}] * 6, [{"transform": 75, "wait": 12}] * 4)),
    "waiting": lambda: drift(*history([{}] * 5, [{"wait": 30, "transform": 35}] * 4)),
    "speedup": lambda: drift(*history([{"transform": 80, "retry": 20}] * 5, [{}] * 4)),
    "spread": _spread,
    "busy": lambda: drift(*history([{}] * 4, [{"transform": 40}] * 3, days=False)),
    "stable": lambda: drift(*history([{"transform": 100}] * 5, [{"transform": 103}] * 4)),
    "not_enough_runs": lambda: drift(*history([{}] * 2, [{}] * 2)),
}


def test_the_ui_fixtures_are_what_the_backend_returns(schema):
    import json
    import os
    from pathlib import Path

    found = {name: make() for name, make in UI_SCENARIOS.items()}
    for result in found.values():
        schema.validate({"drift": result})
    text = json.dumps(found, indent=2) + "\n"
    fixture = Path(__file__).parents[1] / "ui" / "src" / "reliability" / "fixtures" / "drift.json"
    if os.environ.get("DAGWICK_UPDATE_GOLDEN"):
        fixture.write_text(text, encoding="utf-8")
    assert text == fixture.read_text(encoding="utf-8")
