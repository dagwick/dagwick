"""The one-line run health verdict and the run strip (#151)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from dagwick.health import (
    STRIP_RUNS,
    FailingTask,
    Freshness,
    describe,
    duration_text,
    failing_input,
    failures,
    freshness_input,
    run_strip,
    summarise,
    verdict,
)

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def run(state, hours_ago, minutes=12, task=None, n=[0]):  # noqa: B006 - a counter on purpose
    n[0] += 1
    end = NOW - timedelta(hours=hours_ago)
    return {
        "run_id": f"scheduled__{n[0]}",
        "state": state,
        "start": end - timedelta(minutes=minutes),
        "end": end,
        "failed_task": task if state == "failed" else None,
    }


def daily(states, minutes=12, tasks=None, first_hours_ago=2):
    """Daily runs, newest first; ``states`` is a string of s (success) and f (failed)."""
    tasks = tasks or {}
    return [
        run(
            "success" if c == "s" else "failed",
            first_hours_ago + 24 * i,
            minutes,
            tasks.get(i, "extract_api"),
        )
        for i, c in enumerate(states)
    ]


def failed_input(runs):
    """What #148's ``failures`` makes of the runs' ``failed_task``, as the verdict reads it."""
    rows = [
        (r["run_id"], r["failed_task"], None, 1, r["end"])
        for r in runs
        if r["state"] == "failed" and r["failed_task"]
    ]
    return failures([(r["run_id"], r["state"], r["end"]) for r in runs], rows)


def judge(runs, retried=0, finished=100, **inputs):
    inputs.setdefault("failing", failing_input(failed_input(runs)))
    return verdict(
        runs,
        summarise([(r["state"], r["start"], r["end"]) for r in runs], finished, retried, NOW),
        NOW,
        **inputs,
    )


def test_not_enough_runs():
    v = judge(daily("ss"))
    assert v["kind"] == "not_enough"
    assert v["text"] == "2 finished runs in the last 30 days; a verdict needs at least 3."
    assert judge([])["text"].startswith("0 finished runs")
    assert judge(daily("f"))["text"].startswith("1 finished run in")


def test_healthy():
    v = judge(daily("s" * 30))
    assert v == {
        "kind": "healthy",
        "label": "Healthy",
        "text": "30 of 30 runs succeeded, steady at about 12 min.",
    }


def test_healthy_without_a_trend_says_typically():
    assert judge(daily("sss"))["text"] == "3 of 3 runs succeeded, typically about 12 min."


def test_one_old_failure_is_still_healthy():
    v = judge(daily("s" * 20 + "f" + "s" * 9))
    assert v["kind"] == "healthy" and v["text"].startswith("29 of 30 runs succeeded")


def test_flaky_names_the_task_and_says_it_recovers():
    states = "sssfs" * 6  # fails 1 in 5, always followed by a success
    tasks = dict.fromkeys(range(30), "extract_api")
    tasks[3] = "load_orders"  # one of six failures elsewhere: still "almost always"
    v = judge(daily(states, tasks=tasks))
    assert v["kind"] == "flaky"
    assert v["text"] == (
        "fails about 1 run in 5, almost always in `extract_api`, and recovers on the next run."
    )


def test_flaky_without_a_common_task_or_recovery():
    states = "sffsssssss" * 3  # failures come in pairs, so half never recover at once
    tasks = {i: f"task_{i}" for i in range(30)}
    v = judge(daily(states, tasks=tasks))
    assert v == {"kind": "flaky", "label": "Flaky", "text": "fails about 1 run in 5."}


def test_flaky_from_retries_when_no_run_fails():
    v = judge(daily("s" * 10), retried=15, finished=100)
    assert v["kind"] == "flaky"
    assert v["text"] == "runs succeed, but 15% of tasks needed a retry to get there."


def test_broken_since_the_first_failure_of_the_streak():
    runs = daily("ffff" + "s" * 10, tasks=dict.fromkeys(range(4), "load_orders"))
    v = judge(runs)
    since = runs[3]["end"]
    assert v == {
        "kind": "broken",
        "label": f"Broken since {since.day} {since:%b}",
        "text": "the last 4 runs failed in `load_orders`.",
    }


def test_broken_when_every_run_failed():
    v = judge(daily("fff", tasks={0: "a", 1: "a", 2: "b"}))
    assert v["kind"] == "broken"
    assert v["text"] == "all 3 runs in the last 30 days failed mostly in `a`."


def test_last_run_failed_once():
    v = judge(daily("f" + "s" * 29, tasks={0: "load_orders"}))
    assert v == {
        "kind": "failed",
        "label": "Last run failed",
        "text": "it failed in `load_orders`; all 29 runs before it succeeded.",
    }


def stale(days_ago, interval):
    return Freshness(NOW - timedelta(days=days_ago), interval, stale=True)


@pytest.mark.parametrize(
    ("interval", "text"),
    [
        (86400, "last success 3 days ago; it runs daily."),
        (3600, "last success 3 days ago; it runs hourly."),
        (300, "last success 3 days ago; it runs every 5 min."),
        (6 * 3600, "last success 3 days ago; it runs every 6 h."),
        (7 * 86400, "last success 3 days ago; it runs weekly."),
    ],
)
def test_stale_says_how_often_it_runs(interval, text):
    assert judge(daily("s" * 10), freshness=stale(3, interval)) == {
        "kind": "stale",
        "label": "Stale",
        "text": text,
    }


def test_no_freshness_means_no_stale_verdict():
    assert judge(daily("s" * 10, first_hours_ago=24 * 20))["kind"] == "healthy"


def test_getting_slower():
    recent = daily("sss", minutes=41)
    earlier = [run("success", 24 * d, 18) for d in (10, 12, 14, 16)]
    v = judge(recent + earlier)
    assert v["kind"] == "slower"
    assert v["text"] == "about 41 min now, up from 18 min before this week."


def test_getting_faster_is_healthy():
    recent = daily("sss", minutes=10)
    earlier = [run("success", 24 * d, 20) for d in (10, 12, 14, 16)]
    v = judge(recent + earlier)
    assert v["kind"] == "healthy"
    assert v["text"] == "7 of 7 runs succeeded, getting faster at about 10 min."


def test_rules_are_checked_in_order_broken_before_stale():
    v = judge(daily("ff" + "s" * 5, first_hours_ago=100), freshness=stale(4, 86400))
    assert v["kind"] == "broken"


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(42, "42 s"), (90, "2 min"), (150, "3 min"), (3600, "1 h"), (5400, "1 h 30 min")],
)
def test_duration_text_matches_the_ui(seconds, text):
    assert duration_text(seconds) == text


def test_run_strip_is_oldest_first_and_capped():
    runs = daily("fs" * 60)
    strip = run_strip(runs)
    assert len(strip) == STRIP_RUNS
    assert strip[-1]["run_id"] == runs[0]["run_id"]  # newest last
    assert strip[0]["run_id"] == runs[STRIP_RUNS - 1]["run_id"]
    assert strip[-1] == {
        "run_id": runs[0]["run_id"],
        "state": "failed",
        "end": runs[0]["end"].isoformat(),
        "failed_task": "extract_api",
        "flaky": False,
    }


def test_run_strip_keeps_runs_without_an_end_date():
    r = run("success", 1)
    r["end"] = None
    assert run_strip([r])[0]["end"] is None


def test_describe_adds_verdict_and_strip_to_the_summary():
    h = describe(daily("s" * 5), 10, 0, NOW)
    assert h["runs"] == 5 and h["verdict"]["kind"] == "healthy" and len(h["strip"]) == 5


def test_describe_reads_the_failing_tasks():
    runs = daily("ff" + "s" * 5, tasks={0: "load_orders", 1: "load_orders"})
    no_tasks = describe(runs, 10, 0, NOW)["verdict"]["text"]
    assert no_tasks == "the last 2 runs failed."
    named = describe(runs, 10, 0, NOW, None, failed_input(runs))["verdict"]["text"]
    assert named == "the last 2 runs failed in `load_orders`."


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def one(self):
        return self.rows[0]


class _Session:
    """Answers dag_health's queries in order: runs, task counts, failed tasks, retried tasks."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def execute(self, _query):
        return _Result(self.answers.pop(0))


def test_dag_health_finds_the_first_failed_task_of_each_failed_run(monkeypatch):
    from contextlib import contextmanager

    from airflow.utils import session as airflow_session

    from dagwick import health
    from dagwick.health import dag_health

    def at(hours):
        return (NOW - timedelta(hours=hours)).replace(tzinfo=None)  # SQLite gives naive times

    runs = [
        ("r3", "failed", at(3), at(2), "v1"),
        ("r2", "failed", at(27), at(26), "v1"),
        ("r1", "success", at(51), at(50), "v1"),
    ]
    tasks = [  # (run_id, task_id, map_index, try_number, end_date), as #148 reads them
        ("r3", "notify", -1, 1, at(2.1)),  # failed after load_orders: a consequence
        ("r3", "load_orders", -1, 2, at(2.5)),
        ("r2", "extract_api", -1, 1, at(26.5)),
        ("r2", "load_orders", -1, 1, None),
    ]
    session = _Session(runs, [(9, 1)], tasks, [])

    @contextmanager
    def create_session():
        yield session

    monkeypatch.setattr(airflow_session, "create_session", create_session)
    monkeypatch.setattr(health, "freshness", lambda dag_id, now: None)
    h = dag_health("demo", now=NOW)
    assert [s["failed_task"] for s in h["strip"]] == [None, "extract_api", "load_orders"]
    assert [s["run_id"] for s in h["strip"]] == ["r1", "r2", "r3"]
    assert h["verdict"] == {
        "kind": "broken",
        "label": f"Broken since {(NOW - timedelta(hours=26)).day} {NOW:%b}",
        "text": "the last 2 runs failed in `load_orders`.",
    }
    assert h["failing_tasks"][0]["task_id"] == "load_orders"  # #148's own output stays
    assert h["tasks_retried"] == 1 and h["runs"] == 3


# The inputs from #149 (freshness) and #148 (failing tasks).


def test_stale_from_a_freshness_input():
    fresh = Freshness(NOW - timedelta(days=3), 86400, stale=True, missed_runs=2)
    v = judge(daily("s" * 10), freshness=fresh)  # the runs alone look fine
    assert v["text"] == "last success 3 days ago; it runs daily."  # from the schedule


def test_stale_says_when_the_dag_is_paused():
    fresh = Freshness(NOW - timedelta(days=3), 86400, stale=True, is_paused=True)
    v = judge(daily("s" * 10), freshness=fresh)
    assert v["text"] == "last success 3 days ago; it runs daily; the DAG is paused."


def test_freshness_input_reads_what_the_freshness_module_returns():
    from dagwick.freshness import assess, read_schedule

    last = NOW - timedelta(days=3)
    fresh = assess(
        read_schedule({"__type": "DeltaDataIntervalTimetable", "__var": {"delta": 86400.0}}),
        now=NOW,
        last_success=last,
        first_run=NOW - timedelta(days=20),
        start_date=NOW - timedelta(days=20),
        end_date=None,
        is_paused=True,
        count_finished=lambda since, until: 15,
    )
    f = freshness_input(fresh)
    assert f == Freshness(
        last, 86400.0, stale=True, missed_runs=fresh["missed_runs"], is_paused=True
    )
    assert freshness_input(None) is None and freshness_input({}) is None
    manual = freshness_input(
        assess(
            "manual",
            now=NOW,
            last_success=None,
            first_run=None,
            start_date=None,
            end_date=None,
            is_paused=False,
            count_finished=lambda s, u: 0,
        )
    )
    assert manual.no_schedule_reason == "manual" and manual.stale is False


def test_describe_uses_the_schedule_freshness():
    runs = daily("s" * 10, first_hours_ago=72)  # 3 days late for a daily DAG
    weekly = {
        "last_success": runs[0]["end"].isoformat(),
        "expected_interval_seconds": 7 * 86400.0,
        "stale": False,
        "missed_runs": 0,
        "no_schedule_reason": None,
        "is_paused": False,
    }
    assert describe(runs, 10, 0, NOW, weekly)["verdict"]["kind"] == "healthy"
    daily_ = {**weekly, "expected_interval_seconds": 86400.0, "stale": True}
    assert describe(runs, 10, 0, NOW, daily_)["verdict"]["text"] == (
        "last success 3 days ago; it runs daily."
    )


def test_a_late_run_is_not_stale_when_the_schedule_says_so():
    fresh = Freshness(NOW - timedelta(days=3), 7 * 86400, stale=False)
    assert judge(daily("s" * 10, first_hours_ago=72), freshness=fresh)["kind"] == "healthy"


def test_no_schedule_is_never_stale():
    fresh = Freshness(NOW - timedelta(days=20), None, stale=True, no_schedule_reason="manual only")
    assert judge(daily("s" * 5), freshness=fresh)["kind"] == "healthy"


def test_stale_without_a_known_interval_leaves_out_how_often():
    fresh = Freshness(NOW - timedelta(days=3), None, stale=True)
    assert judge(daily("s" * 5), freshness=fresh)["text"] == "last success 3 days ago."


def test_flaky_from_a_failing_task_input():
    runs = daily("sssfs" * 6)
    failing = [FailingTask("extract_api", 5, 5 / 6)]
    v = judge(runs, failing=failing)
    assert v["text"] == (
        "fails about 1 run in 5, almost always in `extract_api`, and recovers on the next run."
    )


def test_broken_and_last_failed_name_the_task_of_the_streak():
    runs = daily("fff" + "s" * 5)
    failing = [
        FailingTask("old_task", 9, 0.6, streak_runs=0),  # most failures, but not now
        FailingTask("load_orders", 3, 0.25, streak_runs=3),
    ]
    assert judge(runs, failing=failing)["text"] == "the last 3 runs failed in `load_orders`."
    once = [FailingTask("old_task", 9, 0.9), FailingTask("notify", 1, 0.1, streak_runs=1)]
    v = judge(daily("f" + "s" * 29), failing=once)
    assert v["text"] == "it failed in `notify`; all 29 runs before it succeeded."


def test_failing_input_reads_what_failures_returns():
    runs = daily("fsff", tasks={0: "a", 2: "a", 3: "b"})
    assert failing_input(failed_input(runs)) == [
        FailingTask("a", 2, 0.667, streak_runs=1),  # #148 rounds share_pct to 0.1
        FailingTask("b", 1, 0.333, streak_runs=0),
    ]
    assert failing_input(None) == [] and failing_input({"failing_tasks": []}) == []
