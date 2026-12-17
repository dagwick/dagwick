"""The reliability level and the summary strip's numbers (#169)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_freshness import timetable_of

from dagwick import settings
from dagwick.reliability import (
    Graph,
    Run,
    reliability_level,
    schedule_freshness,
    summarise_reliability,
    summary,
)
from dagwick.settings import DEFAULT_RELIABILITY, parse_reliability

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
FRESH = {"scheduled": True, "no_schedule_reason": None, "expected_interval_seconds": 3600.0}


def runs(states: str, *, retried: int = 0, tasks: int = 100, hours: float = 24) -> list[Run]:
    """One run per letter, newest first, ``hours`` apart: s = success, f = failed.
    The newest run carries ``retried`` of its ``tasks`` task instances as retried."""
    out = []
    for i, letter in enumerate(states):
        end = NOW - timedelta(hours=1 + i * hours)
        out.append(
            Run(
                f"r{i}",
                {"s": "success", "f": "failed"}[letter],
                start=end - timedelta(minutes=5),
                end=end,
                tasks_finished=tasks,
                tasks_retried=retried if i == 0 else 0,
            )
        )
    return out


def old_failures(successes: int, failures: int) -> list[Run]:
    """``successes`` recent successful runs, then ``failures`` failed runs 10+ days old."""
    return runs("s" * successes + "f" * failures, hours=10 * 24 / max(successes, 1))


def codes(result) -> list[str]:
    return [r["code"] for r in result["reasons"]]


# Each case: the runs, the freshness, the expected level and reason codes. The first
# rule that matches wins: not enough runs, unreliable, reliable, at risk.
CASES = {
    "9 runs: not enough": (runs("s" * 9), None, "not_enough_runs", ["not_enough_runs"]),
    "9 runs, all failed: still not enough": (
        runs("f" * 9),
        None,
        "not_enough_runs",
        ["not_enough_runs"],
    ),
    "10 runs: enough": (runs("s" * 10), None, "reliable", None),
    "last run failed": (runs("f" + "s" * 49), None, "unreliable", ["last_run_failed"]),
    "success rate below 90%": (
        old_failures(89, 11),
        None,
        "unreliable",
        ["low_success_rate"],
    ),
    "success rate exactly 90%: not unreliable": (
        old_failures(90, 10),
        None,
        "at_risk",
        ["success_rate"],
    ),
    "success rate exactly 98%: reliable": (old_failures(49, 1), None, "reliable", None),
    "success rate 97.9%: at risk": (old_failures(46, 1), None, "at_risk", ["success_rate"]),
    "stale": (runs("s" * 10), {**FRESH, "stale": True}, "unreliable", ["stale"]),
    "no schedule: never stale": (
        runs("s" * 10),
        {**FRESH, "scheduled": False, "no_schedule_reason": "manual", "stale": True},
        "reliable",
        None,
    ),
    "retry rate 2%: at risk": (
        runs("s" * 10, retried=20, tasks=100),
        None,
        "at_risk",
        ["retry_rate"],
    ),
    "retry rate just under 2%: reliable": (
        runs("s" * 10, retried=19, tasks=100),
        None,
        "reliable",
        None,
    ),
    "failed run 3 days ago: at risk": (
        runs("ssssf" + "s" * 45, hours=18),
        None,
        "at_risk",
        ["recent_failure"],
    ),
    "every unreliable reason is given": (
        runs("f" + "s" * 4 + "f" * 5),
        {**FRESH, "stale": True},
        "unreliable",
        ["last_run_failed", "low_success_rate", "stale"],
    ),
}


@pytest.mark.parametrize(("dag_runs", "fresh", "level", "want"), CASES.values(), ids=CASES)
def test_level_rules(dag_runs, fresh, level, want):
    result = reliability_level(dag_runs, [], NOW, DEFAULT_RELIABILITY, fresh)
    assert result["level"] == level
    assert (
        result["label"]
        == {
            "not_enough_runs": "Not enough runs",
            "unreliable": "Unreliable",
            "at_risk": "At risk",
            "reliable": "Reliable",
        }[level]
    )
    if want is not None:
        assert codes(result) == want
    assert all(r["text"] for r in result["reasons"])
    assert result["reason"] == ("not_enough_runs" if level == "not_enough_runs" else None)


def test_at_risk_names_only_the_rules_it_failed():
    result = reliability_level(runs("ss" + "f" + "s" * 47, hours=12), [], NOW, {})
    assert result["level"] == "at_risk"
    assert result["reasons"] == [
        {"code": "recent_failure", "text": "1 failed run in the last 7 days"},
    ]


def test_retry_rate_reason_text():
    result = reliability_level(runs("s" * 10, retried=40, tasks=100), [], NOW, {})
    # 40 of 1000 task instances: 4%.
    assert result["reasons"] == [{"code": "retry_rate", "text": "4% of tasks retried"}]


def test_reliable_lists_what_it_passed():
    result = reliability_level(runs("s" * 10, retried=1, tasks=100), [], NOW, {})
    assert result["reasons"] == [
        {"code": "success_rate", "text": "100% of runs succeeded"},
        {"code": "retry_rate", "text": "0.1% of tasks retried"},
        {"code": "recent_failure", "text": "No failed run in the last 7 days"},
    ]


def test_not_enough_runs_text():
    result = reliability_level(runs("s"), [], NOW, {})
    assert result["reasons"][0]["text"] == "1 finished run in 30 days; 10 needed"


def test_stale_text_names_the_last_success_and_the_schedule():
    dag_runs = runs("s" * 10, hours=24)
    result = reliability_level(dag_runs, [], NOW, {}, {**FRESH, "stale": True})
    assert result["reasons"] == [
        {"code": "stale", "text": "Last success 1 h ago; it runs hourly"},
    ]


def test_thresholds_come_from_the_settings():
    dag_runs = old_failures(46, 1)  # 97.9%
    assert reliability_level(dag_runs, [], NOW, {})["level"] == "at_risk"
    custom = parse_reliability("reliable_success:95, min_runs:60")
    assert reliability_level(dag_runs, [], NOW, custom)["level"] == "not_enough_runs"
    custom = parse_reliability("reliable_success:95")
    result = reliability_level(dag_runs, [], NOW, custom)
    assert result["level"] == "reliable"
    assert result["thresholds"]["reliable_success"] == 95
    # A quiet week is a setting too: a failure 10 days ago counts with quiet_days:14.
    custom = parse_reliability("reliable_success:95, quiet_days:14")
    assert reliability_level(dag_runs, [], NOW, custom)["level"] == "at_risk"


def test_runs_with_unknown_task_counts_have_no_retry_rate():
    dag_runs = [Run(f"r{i}", "success", end=NOW - timedelta(days=i + 1)) for i in range(10)]
    assert reliability_level(dag_runs, [], NOW, {})["level"] == "reliable"


# --- the summary strip -------------------------------------------------------------------


def test_summary_counts_recent_failures_and_keeps_freshness():
    dag_runs = runs("sfsss" + "f", hours=36)  # failures 1.5 and 7.5 days ago
    fresh = {**FRESH, "stale": False}
    s = summary(dag_runs, NOW, fresh, {})
    assert s["quiet_days"] == 7
    assert s["failed_recently"] == 1
    assert s["last_success"]["run_id"] == "r0"
    assert s["last_failure"]["run_id"] == "r1"
    assert s["freshness"] == fresh
    assert summary(dag_runs, NOW, fresh, {"quiet_days": 10})["failed_recently"] == 2
    assert summary([], NOW)["freshness"] is None


def test_the_response_validates(tmp_path):
    import jsonschema

    document = json.loads(
        (Path(__file__).parent / "schemas" / "reliability.json").read_text(encoding="utf-8")
    )
    validator = jsonschema.validators.validator_for(document)(
        document, format_checker=jsonschema.FormatChecker()
    )
    for dag_runs in (runs("ss"), runs("sssss"), runs("f" + "s" * 9)):
        result = summarise_reliability(
            dag_runs, [], Graph(), NOW, DEFAULT_RELIABILITY, freshness={**FRESH, "stale": True}
        )
        validator.validate(result)


# --- staleness from the serialized timetable (#149), without a query --------------------


def _dag(schedule) -> dict:
    return {"dag": {"timetable": timetable_of(schedule)}}


def test_a_daily_dag_whose_last_success_is_three_days_old_is_stale():
    dag_runs = [Run("r0", "success", end=NOW - timedelta(days=3), run_type="scheduled")]
    fresh = schedule_freshness(_dag("@daily"), dag_runs, NOW)
    assert fresh == {
        "scheduled": True,
        "no_schedule_reason": None,
        "expected_interval_seconds": 86400.0,
        "stale": True,
    }


def test_a_daily_dag_that_succeeded_today_is_fresh():
    dag_runs = [Run("r0", "success", end=NOW - timedelta(hours=2))]
    assert schedule_freshness(_dag("@daily"), dag_runs, NOW)["stale"] is False


def test_a_manual_dag_has_no_schedule():
    dag_runs = [Run("r0", "success", end=NOW - timedelta(days=20))]
    fresh = schedule_freshness(_dag(None), dag_runs, NOW)
    assert fresh["scheduled"] is False
    assert fresh["no_schedule_reason"] == "manual"
    assert fresh["stale"] is False


# --- the [dagwick] reliability setting ----------------------------------------------------


@pytest.mark.parametrize("raw", [None, "", " , "])
def test_unset_reliability_keeps_the_defaults(raw):
    assert parse_reliability(raw) == DEFAULT_RELIABILITY


def test_reliability_values():
    assert parse_reliability(
        "reliable_success:99.5, unreliable_success: 80, reliable_retry_rate:5, "
        "quiet_days:14, min_runs:10"
    ) == {
        "reliable_success": 99.5,
        "unreliable_success": 80.0,
        "reliable_retry_rate": 5.0,
        "quiet_days": 14,
        "min_runs": 10,
    }


@pytest.mark.parametrize(
    "raw",
    [
        "reliable_success:abc",
        "reliable_success:101",
        "reliable_retry_rate:-1",
        "quiet_days:0",
        "quiet_days:1.5",
        "min_runs:-3",
        "nope:5",
        "reliable_success",
    ],
)
def test_invalid_reliability_values_are_logged_and_ignored(raw, caplog):
    assert parse_reliability(raw) == DEFAULT_RELIABILITY
    assert "dagwick: ignoring" in caplog.text


def test_valid_entries_survive_an_invalid_one(caplog):
    assert parse_reliability("min_runs:3, quiet_days:x")["min_runs"] == 3
    assert "quiet_days" in caplog.text


def test_success_thresholds_out_of_order_fall_back(caplog):
    result = parse_reliability("reliable_success:85, unreliable_success:95, min_runs:3")
    assert result["reliable_success"] == 98 and result["unreliable_success"] == 90
    assert result["min_runs"] == 3
    assert "using the defaults" in caplog.text


def test_reliability_reads_airflow_config(monkeypatch):
    monkeypatch.setenv("AIRFLOW__DAGWICK__RELIABILITY", "min_runs:10")
    assert settings.reliability()["min_runs"] == 10
    monkeypatch.delenv("AIRFLOW__DAGWICK__RELIABILITY")
    assert settings.reliability() == DEFAULT_RELIABILITY


def test_unreadable_reliability_config_falls_back(monkeypatch, caplog):
    from airflow.configuration import conf

    def boom(*args, **kwargs):
        raise RuntimeError("broken config")

    monkeypatch.setattr(conf, "get", boom)
    assert settings.reliability() == DEFAULT_RELIABILITY
    assert "could not read [dagwick]" in caplog.text
