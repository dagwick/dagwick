"""Retry outcomes (#172): flaky tasks apart from failing ones, and flaky runs."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dagwick.reliability import (
    FAILING,
    FLAKY,
    FLAKY_MIN_RETRIES,
    FLAKY_SHARE_PCT,
    MAX_MARKS,
    OCCASIONAL,
    Graph,
    Run,
    Try,
    classify,
    flaky_runs,
    retry_outcomes,
    summarise_reliability,
)

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)


def _run(i: int, state: str = "success", version: str | None = "v1") -> Run:
    """Run i ended i hours before NOW: r0 is the newest."""
    start = NOW - timedelta(hours=i + 1)
    return Run(f"r{i}", state, start, start + 10 * MIN, version=version)


def _chain(run: Run, task: str, states: list[str], map_index: int = -1, max_tries=2):
    """One task instance's tries, a minute each, a minute apart. ``max_tries`` may be a
    list, one per try (a manual clear raises it)."""
    limits = max_tries if isinstance(max_tries, list) else [max_tries] * len(states)
    return [
        Try(
            run.run_id,
            task,
            n + 1,
            state,
            run.start + 2 * n * MIN,
            run.start + (2 * n + 1) * MIN,
            map_index=map_index,
            max_tries=limits[n],
        )
        for n, state in enumerate(states)
    ]


def _rows(runs, tries):
    return {row["task_id"]: row for row in retry_outcomes(runs, tries, NOW, {})["tasks"]}


def test_no_runs_and_no_retries():
    assert retry_outcomes([], [], NOW, {}) == {"tasks": [], "flaky_runs": None, "reason": "no_runs"}
    run = _run(0)
    result = retry_outcomes([run], _chain(run, "extract", ["success"]), NOW, {})
    assert result == {"tasks": [], "flaky_runs": {"recovered": 0, "failed": 0}, "reason": None}


def test_a_recovered_retry():
    runs = [_run(i) for i in range(5)]
    tries = [t for r in runs for t in _chain(r, "extract", ["success"])]
    tries += _chain(runs[0], "load", ["failed", "success"])
    tries += _chain(runs[1], "load", ["success"])
    row = _rows(runs, tries)["load"]
    assert row["pattern"] == FLAKY  # 1 of 2 runs: 50 %
    assert (row["retried"], row["recovered"], row["exhausted"]) == (1, 1, 0)
    assert (row["retried_runs"], row["runs"], row["mapped"]) == (1, 2, None)
    assert row["overhead_seconds"] == 120.0  # final start minus first start
    assert row["marks"] == [{"outcome": "recovered", "run_id": "r0", "map_index": -1}]
    assert row["latest"] == {"run_id": "r0", "map_index": -1, "try_number": 2}


def test_exhausted_retries_are_failing():
    run = _run(0, "failed")
    row = _rows([run], _chain(run, "load", ["failed", "failed", "failed"]))["load"]
    assert row["pattern"] == FAILING
    assert (row["recovered"], row["exhausted"]) == (0, 1)
    assert row["marks"][0]["outcome"] == "exhausted"
    assert row["latest"]["try_number"] == 3


def test_mixed_outcomes_are_failing_and_marks_are_oldest_first():
    runs = [_run(i, "failed" if i == 1 else "success") for i in range(3)]
    tries = _chain(runs[2], "load", ["failed", "success"])
    tries += _chain(runs[1], "load", ["failed", "failed"])
    tries += _chain(runs[0], "load", ["failed", "success"])
    row = _rows(runs, tries)["load"]
    assert row["pattern"] == FAILING
    assert [m["outcome"] for m in row["marks"]] == ["recovered", "exhausted", "recovered"]
    assert [m["run_id"] for m in row["marks"]] == ["r2", "r1", "r0"]
    assert row["latest"]["run_id"] == "r0"


def test_mapped_tasks_count_per_map_index_in_one_row():
    run = _run(0)
    tries = []
    for i in range(12):
        tries += _chain(run, "fan", ["failed", "success"] if i < 4 else ["success"], map_index=i)
    rows = _rows([run], tries)
    assert list(rows) == ["fan"]
    assert (rows["fan"]["retried"], rows["fan"]["mapped"], rows["fan"]["runs"]) == (4, 4, 1)
    assert {m["map_index"] for m in rows["fan"]["marks"]} == {0, 1, 2, 3}


def test_a_manual_clear_is_not_a_retry():
    run = _run(0)
    # Failed once without retries, then a user cleared it (max_tries 0 -> 1): it passed.
    tries = _chain(run, "load", ["failed", "success"], max_tries=[0, 1])
    # Succeeded, then cleared and run again: Airflow never retries a success.
    tries += _chain(run, "extract", ["success", "success"], max_tries=None)
    assert retry_outcomes([run], tries, NOW, {})["tasks"] == []


def test_a_retry_after_a_manual_clear_still_counts():
    run = _run(0)
    tries = _chain(run, "load", ["failed", "failed", "success"], max_tries=[0, 2, 2])
    row = _rows([run], tries)["load"]
    assert row["recovered"] == 1
    assert row["overhead_seconds"] == 120.0  # from the try after the clear


@pytest.mark.parametrize("final", ["upstream_failed", "skipped"])
def test_upstream_failed_and_skipped_are_never_outcomes(final):
    run = _run(0, "failed")
    tries = [
        *_chain(run, "load", ["failed", "failed"]),
        Try(run.run_id, "load", 3, final, None, None, max_tries=2),
    ]
    assert retry_outcomes([run], tries, NOW, {})["tasks"] == []


def test_failing_comes_first_then_overhead():
    runs = [_run(i, "failed" if i == 0 else "success") for i in range(2)]
    tries = _chain(runs[0], "short_fail", ["failed", "failed"])
    tries += _chain(runs[1], "long", ["failed", "failed", "failed", "success"])
    tries += _chain(runs[1], "short", ["failed", "success"])
    assert [r["task_id"] for r in retry_outcomes(runs, tries, NOW, {})["tasks"]] == [
        "short_fail",
        "long",
        "short",
    ]


def test_marks_keep_the_newest():
    runs = [_run(i) for i in range(MAX_MARKS + 5)]
    tries = [t for r in runs for t in _chain(r, "load", ["failed", "success"])]
    row = _rows(runs, tries)["load"]
    assert row["retried"] == MAX_MARKS + 5
    assert len(row["marks"]) == MAX_MARKS
    assert row["marks"][-1]["run_id"] == "r0"


# --- Classification at each boundary ------------------------------------------------


def test_classification_boundaries():
    assert FLAKY_SHARE_PCT == 10.0 and FLAKY_MIN_RETRIES == 3
    assert classify(1, 1, 1, 100) == FAILING  # one exhausted is enough
    assert classify(5, 0, 5, 5) == FLAKY
    assert classify(1, 0, 1, 10) == FLAKY  # exactly 10 %
    assert classify(1, 0, 1, 11) == OCCASIONAL  # just under
    assert classify(3, 0, 3, 100) == FLAKY  # exactly three retries
    assert classify(2, 0, 2, 100) == OCCASIONAL
    assert classify(2, 0, 1, 100) == OCCASIONAL  # two mapped instances in one run
    assert classify(1, 0, 1, 0) == OCCASIONAL


# --- Flaky runs -----------------------------------------------------------------------


def test_a_failed_run_recovered_on_the_same_version():
    runs = [_run(3, "failed"), _run(2, "success"), _run(1, "failed"), _run(0, "failed")]
    assert flaky_runs(runs) == {"recovered": 1, "failed": 3}


def test_a_code_change_between_runs_is_not_a_flaky_run():
    runs = [_run(1, "failed", "v1"), _run(0, "success", "v2")]
    assert flaky_runs(runs) == {"recovered": 0, "failed": 1}


def test_flaky_runs_need_the_version():
    runs = [_run(1, "failed", None), _run(0, "success", None)]
    assert flaky_runs(runs) is None
    # Some runs record it: the pairs with an unknown side are left out.
    runs = [_run(3, "failed", None), _run(2, "success", None)]
    runs += [_run(1, "failed"), _run(0, "success")]
    assert flaky_runs(runs) == {"recovered": 1, "failed": 2}


def test_flaky_runs_count_the_whole_window_not_only_the_detail_runs():
    runs = [_run(i, "success") for i in range(70)] + [_run(80, "failed"), _run(79, "success")]
    result = summarise_reliability(runs, [], Graph(), NOW)
    assert result["retries"]["flaky_runs"] == {"recovered": 1, "failed": 1}


def test_the_response_matches_the_schema():
    import jsonschema

    path = Path(__file__).parent / "schemas" / "reliability.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    runs = [_run(i) for i in range(3)]
    tries = [t for r in runs for t in _chain(r, "load", ["failed", "success"], map_index=0)]
    result = summarise_reliability(runs, tries, Graph({"load": frozenset()}), NOW)
    assert result["retries"]["tasks"][0]["mapped"] == 1
    jsonschema.validate(result, document, format_checker=jsonschema.FormatChecker())
