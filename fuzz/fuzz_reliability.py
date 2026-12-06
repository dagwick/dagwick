"""Fuzz target: the Run reliability summary (`summarise_reliability`, #167).

Runs and tries come from the database, where any timestamp, state or version can be
missing, out of order or odd (clock skew, manual clears, mapped tasks, retries read
from two tables). For any such records the summary must be built without an
exception, be plain JSON, and keep its counts consistent.

Run with Atheris (Linux), or through ClusterFuzzLite (.clusterfuzzlite/):

    python fuzz/fuzz_reliability.py -atheris_runs=100000
"""

from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timedelta, timezone

from dagwick.reliability import (
    DETAIL_RUNS,
    MAX_RUNS,
    Graph,
    Limits,
    Run,
    Try,
    summarise_reliability,
)

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
STATES = ("success", "failed", "up_for_retry", "skipped", "upstream_failed", "running", None)
TASKS = ("a", "b", "c", "d")


def _when(rng: random.Random) -> datetime | None:
    if rng.random() < 0.15:
        return None
    moment = NOW - timedelta(seconds=rng.uniform(-60, 40 * 86400))
    return moment.replace(tzinfo=None) if rng.random() < 0.2 else moment  # SQLite: naive


def _records(data: bytes):
    rng = random.Random(data)
    graph = Graph(
        {t: frozenset(rng.sample(TASKS[:i], rng.randint(0, i))) for i, t in enumerate(TASKS)}
    )
    old = Graph({t: frozenset() for t in TASKS[: rng.randint(0, 4)]})
    runs = [
        Run(
            f"r{i}",
            rng.choice(("success", "failed")),
            _when(rng),
            _when(rng),
            version=rng.choice((None, "v1", "v2", "gone")),
            tasks_finished=rng.choice((None, rng.randint(0, 50))),
            tasks_retried=rng.choice((None, rng.randint(0, 50))),
        )
        for i in range(rng.choice((0, 1, 3, 20, DETAIL_RUNS + 5)))
    ]
    tries = [
        Try(
            f"r{rng.randint(0, max(len(runs), 1))}",
            rng.choice((*TASKS, "not_in_graph")),
            rng.randint(0, 4),
            rng.choice(STATES),
            _when(rng),
            _when(rng),
            queued=_when(rng),
            scheduled=_when(rng),
            map_index=rng.choice((-1, -1, 0, 1, 2)),
            max_tries=rng.choice((None, 0, 1, 3)),
            pool=rng.choice((None, "default_pool", "p")),
            pool_slots=rng.randint(0, 3),
            rescheduled=rng.random() < 0.1,
            first_poke=_when(rng),
        )
        for _ in range(rng.randint(0, 200))
    ]
    pools = {"p": rng.choice((-1, 0, 1, 4))}
    return runs, tries, graph, {"v1": old}, pools


def TestOneInput(data: bytes) -> None:
    runs, tries, graph, graphs, pools = _records(data)
    result = summarise_reliability(
        runs,
        tries,
        graph,
        NOW,
        graphs=graphs,
        graph_version="v2",
        limits=Limits(max_active_tasks=2),
        pools=pools,
    )
    json.dumps(result, allow_nan=False)  # plain, finite JSON
    window, summary = result["window"], result["summary"]
    assert window["runs"] == min(len(runs), MAX_RUNS) == summary["runs"]
    assert window["detail_runs"] == min(len(runs), DETAIL_RUNS)
    assert sum(window["graph_versions"].values()) == window["detail_runs"]
    assert summary["succeeded"] + summary["failed"] == summary["runs"]
    for rate in (summary["success_rate"], summary["retry_rate"]):
        assert rate is None or rate >= 0
    for name in ("level", "summary", "critical_path", "drift", "retries", "time_lost"):
        assert "reason" in result[name], name


def main() -> None:
    import atheris

    atheris.instrument_all()
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
