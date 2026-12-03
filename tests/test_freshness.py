from __future__ import annotations

import datetime as dt
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from conftest import roundtrip

from dagwick import freshness
from dagwick.freshness import Schedule, assess, fire_times, read_schedule

NOW = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
DAY = 86400.0


def timetable_of(schedule, **kwargs):
    """The timetable as the api-server stores it: a serialized DAG's dict."""
    from airflow.sdk import DAG

    try:
        from airflow.serialization.serialized_objects import DagSerialization
    except ImportError:
        from airflow.serialization.serialized_objects import SerializedDAG as DagSerialization

    kwargs.setdefault("start_date", datetime(2026, 1, 1, tzinfo=timezone.utc))
    with DAG("fresh", schedule=schedule, **kwargs) as dag:
        pass
    return DagSerialization.to_dict(roundtrip(dag))["dag"]["timetable"]


# --- reading the serialized timetable ---------------------------------------------


@pytest.mark.parametrize(
    ("schedule", "crons"),
    [
        ("@daily", ("0 0 * * *",)),
        ("0 */6 * * *", ("0 */6 * * *",)),
    ],
)
def test_cron_schedules_are_read(schedule, crons):
    assert read_schedule(timetable_of(schedule)).crons == crons


def test_timedelta_schedule_is_read():
    s = read_schedule(timetable_of(dt.timedelta(hours=2)))
    assert s.delta_seconds == 7200 and not s.calendar


def test_relativedelta_schedule_is_approximate():
    from dateutil.relativedelta import relativedelta

    s = read_schedule(timetable_of(relativedelta(months=1)))
    assert s.calendar and 29 * DAY < s.delta_seconds < 32 * DAY


def test_common_airflow_3_timetables_are_read():
    from airflow.timetables.interval import CronDataIntervalTimetable, DeltaDataIntervalTimetable
    from airflow.timetables.trigger import (
        CronTriggerTimetable,
        DeltaTriggerTimetable,
        MultipleCronTriggerTimetable,
    )

    berlin = read_schedule(
        timetable_of(CronTriggerTimetable("0 3 * * *", timezone="Europe/Berlin"))
    )
    assert berlin.crons == ("0 3 * * *",) and str(berlin.tz) == "Europe/Berlin"
    assert (
        read_schedule(timetable_of(DeltaTriggerTimetable(dt.timedelta(minutes=30)))).delta_seconds
        == 1800
    )
    multi = MultipleCronTriggerTimetable("0 1 * * *", "0 13 * * *", timezone="UTC")
    assert read_schedule(timetable_of(multi)).crons == ("0 1 * * *", "0 13 * * *")
    assert read_schedule(
        timetable_of(CronDataIntervalTimetable("@hourly", timezone="UTC"))
    ).crons == ("0 * * * *",)
    delta = DeltaDataIntervalTimetable(dt.timedelta(days=1))
    assert read_schedule(timetable_of(delta)).delta_seconds == DAY


def test_dags_without_a_schedule_get_a_reason():
    from airflow.sdk import Asset

    assert read_schedule(timetable_of(None)) == "manual"
    assert read_schedule(timetable_of("@once")) == "once"
    assert read_schedule(timetable_of("@continuous", max_active_runs=1)) == "continuous"
    assert read_schedule(timetable_of([Asset("orders")])) == "assets"


def test_asset_or_time_uses_the_time_part():
    from airflow.sdk import Asset
    from airflow.timetables.assets import AssetOrTimeSchedule
    from airflow.timetables.trigger import CronTriggerTimetable

    tt = AssetOrTimeSchedule(
        timetable=CronTriggerTimetable("0 6 * * *", timezone="UTC"), assets=[Asset("orders")]
    )
    assert read_schedule(timetable_of(tt)).crons == ("0 6 * * *",)


def test_other_timetables_are_skipped():
    import pendulum
    from airflow.timetables.events import EventsTimetable

    events = EventsTimetable([pendulum.datetime(2026, 1, 1)])
    assert read_schedule(timetable_of(events)) == "unsupported"
    assert read_schedule({"__type": "my.company.FancyTimetable", "__var": {}}) == "unsupported"
    assert read_schedule({"__type": "x.Y", "__var": {"delta": -5}}) == "unsupported"
    assert read_schedule("garbage") == "unsupported"
    assert read_schedule(None) == "manual"


def test_timezone_forms():
    assert read_schedule(
        {"__type": "a.B", "__var": {"expression": "0 0 * * *", "timezone": 3600}}
    ).tz.utcoffset(None) == timedelta(hours=1)
    bad = read_schedule(
        {"__type": "a.B", "__var": {"expression": "0 0 * * *", "timezone": "Not/AZone"}}
    )
    assert bad.tz == timezone.utc


# --- expected runs ---------------------------------------------------------------


def test_cron_fire_times_follow_the_dag_timezone():
    berlin = read_schedule(timetable_of(_berlin_3am()))
    times, complete = fire_times(berlin, NOW - timedelta(days=2), NOW, None)
    assert complete
    # 03:00 in Berlin is 02:00 UTC in November
    assert times == [
        datetime(2026, 11, 9, 2, tzinfo=timezone.utc),
        datetime(2026, 11, 8, 2, tzinfo=timezone.utc),
    ]


def _berlin_3am():
    from airflow.timetables.trigger import CronTriggerTimetable

    return CronTriggerTimetable("0 3 * * *", timezone="Europe/Berlin")


def test_delta_fire_times_are_anchored_on_the_start_date():
    s = Schedule(delta_seconds=6 * 3600)
    anchor = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
    times, complete = fire_times(s, NOW - timedelta(days=1), NOW, anchor)
    assert complete and len(times) == 4
    assert times[0] == datetime(2026, 11, 9, 7, tzinfo=timezone.utc)


def test_fire_times_are_capped_for_frequent_schedules():
    times, complete = fire_times(
        Schedule(crons=("* * * * *",)), NOW - timedelta(days=30), NOW, None
    )
    assert not complete and len(times) == freshness.MAX_EXPECTED
    times, complete = fire_times(Schedule(delta_seconds=60), NOW - timedelta(days=30), NOW, None)
    assert not complete and len(times) == freshness.MAX_EXPECTED


def test_no_fire_times_in_an_empty_range():
    assert fire_times(Schedule(crons=("@daily",)), NOW, NOW, None) == ([], True)
    assert fire_times(Schedule(delta_seconds=0), NOW - timedelta(days=1), NOW, None) == ([], True)


def test_expected_interval():
    assert freshness.expected_interval(Schedule(crons=("0 0 * * *",)), NOW) == DAY
    assert freshness.expected_interval(Schedule(crons=("0 9 * * 1-5",)), NOW) == DAY  # weekdays
    assert freshness.expected_interval(Schedule(crons=("0 0 1 1 *",)), NOW) == pytest.approx(
        365 * DAY, rel=0.01
    )
    assert freshness.expected_interval(Schedule(crons=("0 0 30 2 *",)), NOW) is None  # never fires


# --- the verdict -------------------------------------------------------------------


def judge(
    schedule, *, last_success=None, finished=0, first_run=None, start=None, end=None, paused=False
):
    calls = []

    def count_finished(since, until):
        calls.append((since, until))
        return finished(since, until) if callable(finished) else finished

    result = assess(
        schedule,
        now=NOW,
        last_success=last_success,
        first_run=first_run,
        start_date=start or datetime(2026, 1, 1, tzinfo=timezone.utc),
        end_date=end,
        is_paused=paused,
        count_finished=count_finished,
    )
    return result, calls


DAILY = Schedule(crons=("0 0 * * *",))


def test_fresh_daily_dag():
    r, calls = judge(DAILY, last_success=NOW - timedelta(hours=11), finished=29)
    assert r["scheduled"] and not r["stale"]
    assert r["expected_interval_seconds"] == DAY and r["stale_after_seconds"] == 2 * DAY
    assert r["age_seconds"] == 11 * 3600
    assert r["last_success"] == (NOW - timedelta(hours=11)).isoformat()
    # 30 midnights in the window, but the latest one gets a day to finish: 29 expected
    assert r["missed_runs"] == 0
    _since, until = calls[0]
    assert until == NOW - timedelta(days=1)
    assert r["missed_since"] == (NOW - timedelta(days=30)).isoformat()


def test_stale_after_two_intervals_with_missed_runs():
    r, _ = judge(DAILY, last_success=NOW - timedelta(days=3), finished=26)
    assert r["stale"] and r["missed_runs"] == 3
    assert r["age_seconds"] == 3 * DAY


def test_failed_runs_are_not_missed_but_the_data_is_still_stale():
    # every run happened (and failed): nothing missed, yet the data is stale
    r, _ = judge(DAILY, last_success=NOW - timedelta(days=10), finished=29)
    assert r["stale"] and r["missed_runs"] == 0


def test_paused_dag_is_reported_with_its_missed_runs():
    r, _ = judge(DAILY, last_success=NOW - timedelta(days=5), finished=25, paused=True)
    assert r["is_paused"] and r["stale"] and r["missed_runs"] == 4


def test_new_dag_is_only_checked_since_its_first_run():
    first = NOW - timedelta(days=1, hours=12)  # yesterday's midnight
    r, calls = judge(DAILY, last_success=None, first_run=first, finished=1)
    assert not r["stale"]  # it has not had two days yet
    assert r["missed_runs"] == 0  # yesterday's run happened; today's still has time
    assert calls[0][0] < first


def test_never_succeeded_is_stale_once_it_had_the_time():
    r, _ = judge(DAILY, last_success=None, finished=0)
    assert r["stale"] and r["last_success"] is None and r["age_seconds"] is None
    assert r["missed_runs"] == 29


def test_start_date_bounds_the_window():
    r, _ = judge(
        DAILY, last_success=NOW - timedelta(hours=1), start=NOW - timedelta(days=5), finished=0
    )
    assert r["missed_runs"] == 4  # midnights of days -4..-1; tonight's still has time


def test_ended_schedule_is_never_stale():
    r, _ = judge(
        DAILY, last_success=NOW - timedelta(days=20), end=NOW - timedelta(days=19), finished=11
    )
    assert not r["stale"]


def test_frequent_schedule_checks_a_shorter_window():
    r, calls = judge(
        Schedule(crons=("* * * * *",)), last_success=NOW - timedelta(minutes=1), finished=1990
    )
    assert r["missed_runs"] == 10
    since, until = calls[0]
    assert (until - since) < timedelta(days=2)
    assert r["missed_since"] == (since + timedelta(microseconds=1)).isoformat()


def test_naive_last_success_is_utc():
    r, _ = judge(DAILY, last_success=(NOW - timedelta(hours=2)).replace(tzinfo=None), finished=29)
    assert r["last_success"].endswith("+00:00") and not r["stale"]


@pytest.mark.parametrize("reason", ["manual", "once", "continuous", "assets", "unsupported"])
def test_no_schedule_is_a_note_not_an_alarm(reason):
    r, calls = judge(reason, last_success=NOW - timedelta(days=300))
    assert r["no_schedule_reason"] == reason
    assert not r["scheduled"] and not r["stale"] and r["missed_runs"] is None
    assert r["expected_interval_seconds"] is None and calls == []
    assert r["age_seconds"] == 300 * DAY  # the last success is still shown


def test_a_cron_that_never_fires_is_unsupported():
    r, _ = judge(Schedule(crons=("0 0 30 2 *",)))
    assert r["no_schedule_reason"] == "unsupported" and not r["stale"]


# --- against a real database --------------------------------------------------------


@pytest.fixture
def db(monkeypatch):
    """An in-memory database with just the columns freshness reads.

    The full Airflow tables need columns that change between Airflow versions; the
    queries only touch these, by the same names.
    """
    from airflow.utils import session as airflow_session
    from sqlalchemy import Boolean, Column, DateTime, MetaData, String, Table, create_engine
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite://")
    meta = MetaData()
    Table("dag", meta, Column("dag_id", String, primary_key=True), Column("is_paused", Boolean))
    Table(
        "dag_run",
        meta,
        Column("id", String, primary_key=True),
        *(Column(c, String) for c in ("dag_id", "run_type", "state")),
        *(Column(c, DateTime) for c in ("run_after", "end_date")),
    )
    meta.create_all(engine)

    @contextmanager
    def session():
        with Session(engine) as s:
            yield s

    monkeypatch.setattr(airflow_session, "create_session", session)
    yield engine, meta
    engine.dispose()


def _insert(db, *, paused, runs):
    engine, meta = db
    with engine.begin() as conn:
        conn.execute(meta.tables["dag"].insert().values(dag_id="fresh", is_paused=paused))
        for i, (run_type, state, run_after) in enumerate(runs):
            conn.execute(
                meta.tables["dag_run"]
                .insert()
                .values(
                    id=str(i),
                    dag_id="fresh",
                    run_type=run_type,
                    state=state,
                    run_after=run_after,
                    end_date=run_after + timedelta(minutes=5),
                )
            )


def test_dag_freshness_reads_the_database(db):
    midnight = NOW.replace(hour=0)
    runs = [("scheduled", "success", midnight - timedelta(days=d)) for d in range(3, 31)]
    runs.append(
        ("manual", "success", NOW - timedelta(days=2, hours=1))
    )  # delivers data, not a scheduled run
    runs.append(("scheduled", "running", midnight - timedelta(days=2)))  # never finished
    _insert(db, paused=True, runs=runs)
    data = {
        "dag": {"timetable": timetable_of("@daily"), "start_date": datetime(2026, 1, 1).timestamp()}
    }
    r = freshness.dag_freshness("fresh", data, NOW)
    assert r["is_paused"] is True
    assert (
        r["last_success"] == (NOW - timedelta(days=2, hours=1) + timedelta(minutes=5)).isoformat()
    )
    assert r["stale"] is True  # two days and an hour ago, daily schedule
    # 30-day window: midnights -29..-1 expected; -3..-29 ran, -2 is still running
    assert r["missed_runs"] == 2


def test_dag_freshness_without_a_schedule_or_runs(db):
    _insert(db, paused=False, runs=[])
    r = freshness.dag_freshness("fresh", {"dag": {"timetable": timetable_of(None)}}, NOW)
    assert r["no_schedule_reason"] == "manual" and r["last_success"] is None
    assert r["is_paused"] is False
    assert freshness.dag_freshness("fresh", None, NOW)["no_schedule_reason"] == "manual"


def test_dag_health_includes_freshness_and_survives_its_errors(monkeypatch, caplog):
    from airflow.models.serialized_dag import SerializedDagModel

    from dagwick import health

    monkeypatch.setattr(SerializedDagModel, "get", classmethod(lambda cls, dag_id: None))
    monkeypatch.setattr(freshness, "dag_freshness", lambda dag_id, data, now: {"stale": False})
    assert health.freshness("x", NOW) == {"stale": False}

    def boom(*args):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(freshness, "dag_freshness", boom)
    assert health.freshness("x", NOW) is None
    assert "could not read freshness" in caplog.text
