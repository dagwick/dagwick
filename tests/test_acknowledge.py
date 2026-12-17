from __future__ import annotations

from datetime import date
from textwrap import dedent

import pytest

from dagwick import Context
from dagwick.acknowledge import Ack, ack_comments, acknowledgements
from dagwick.api import fleet_entry
from dagwick.core import registered_checks, score_dag

# The checks a DAG may break on purpose. Changing this list is a policy decision.
ACKNOWLEDGEABLE = {
    "catchup",
    "retries",
    "dynamic_start_date",  # rarely right: say why the start_date can't be fixed
    "max_active_runs",
    "schedule",
    "depends_on_past",  # each run may have to build on the one before
    "decomposition",
    "isolated_tasks",  # a task can be independent on purpose (housekeeping, say)
    "retry_alerts",
    "failure_alerts",  # with a reason saying where failures are alerted instead
    "deadline_alerts",  # with a reason saying how a late run is noticed instead
    "auto_pause",  # with a reason saying what stops the DAG when it keeps failing
    "sensor_slots",  # with a reason saying why the sensor must keep its slot
}


PLAIN = "x = 1\n"


def by_id(report):
    return {c["id"]: c for c in report["checks"]}


# --- reading the comment ------------------------------------------------------


def test_reads_check_ids_and_reason():
    source = "catchup=True,  # dagwick: ack catchup -- backfills daily files\n"
    assert dict(acknowledgements(source)) == {"catchup": "backfills daily files"}


def test_several_ids_case_and_dashes():
    source = dedent(
        """
        # DagWick: ACK Retries, catchup — inserts are not idempotent
        x = 1  #dagwick:ack schedule
        """
    )
    assert dict(acknowledgements(source)) == {
        "retries": "inserts are not idempotent",
        "catchup": "inserts are not idempotent",
        "schedule": "",
    }


def test_repeated_comments_join_their_reasons():
    source = (
        "# dagwick: ack retries -- one\n# dagwick: ack retries -- two\n# dagwick: ack retries\n"
    )
    assert acknowledgements(source)["retries"] == "one; two"


@pytest.mark.parametrize(
    "source",
    [
        'doc = "# dagwick: ack retries -- inside a string"\n',
        "# dagwick: retries -- no ack keyword\n",
        "# something else entirely\n",
        'broken = """never closed\n',
    ],
)
def test_ignores_strings_other_comments_and_broken_source(source):
    assert dict(acknowledgements(source)) == {}


# --- scoring ------------------------------------------------------------------


def test_acknowledged_checks_leave_the_score_and_keep_the_reason(dim):
    source = "# dagwick: ack retries, catchup -- inserts are not idempotent\n"
    before = score_dag(dim, Context(source=PLAIN))  # source checks run in both
    after = score_dag(dim, Context(source=source))
    checks = by_id(after)

    for check_id in ("retries", "catchup"):
        c = checks[check_id]
        assert c["status"] == "ack"
        assert c["ack_reason"] == "inserts are not idempotent"
        assert c["points"] == 0 and c["fix"] == "" and c["items"] == []
        assert c["message"] == by_id(before)[check_id]["message"]  # still says what is broken

    weight = checks["retries"]["weight"] + checks["catchup"]["weight"]
    assert after["max_points"] == before["max_points"] - weight
    assert after["score"] > before["score"]
    assert after["counts"]["ack"] == 2 and before["counts"]["ack"] == 0


def test_checks_that_cannot_be_acknowledged_are_still_scored(dim):
    source = "# dagwick: ack owner, execution_timeout, naming -- we know\n"
    before = score_dag(dim, Context(source=PLAIN))  # source checks run in both
    after = score_dag(dim, Context(source=source))
    for check_id in ("owner", "execution_timeout", "naming"):
        c = by_id(after)[check_id]
        assert c["status"] == by_id(before)[check_id]["status"]
        assert c["ack_reason"] == ""
        assert "can't be acknowledged" in c["ack_note"]
    assert after["score"] == before["score"]


def test_an_acknowledgement_without_a_reason_is_ignored_and_says_what_is_needed(dim):
    source = "# dagwick: ack failure_alerts, retries\n"
    checks = by_id(score_dag(dim, Context(source=source)))
    assert checks["failure_alerts"]["status"] == "fail"
    assert "where failures are alerted instead" in checks["failure_alerts"]["ack_note"]
    assert checks["retries"]["status"] == "fail"
    assert "why this DAG breaks the check on purpose" in checks["retries"]["ack_note"]


def test_acknowledging_a_passing_check_changes_nothing(shining):
    report = score_dag(shining, Context(source="# dagwick: ack retries -- not needed\n"))
    assert report["score"] == 100.0
    c = by_id(report)["retries"]
    assert c["status"] == "pass" and c["ack_reason"] == c["ack_note"] == ""


def test_acknowledged_checks_are_not_fleet_issues(dim):
    report = score_dag(dim, Context(source="# dagwick: ack retries -- not idempotent\n"))
    entry = fleet_entry("dim", False, "", report)
    assert "retries" not in {i["id"] for i in entry["issues"]}
    assert entry["counts"]["ack"] == 1


def test_only_the_agreed_checks_can_be_acknowledged():
    allowed = {c.id for c in registered_checks() if c.acknowledgeable}
    assert allowed == ACKNOWLEDGEABLE
    hints = {c.id for c in registered_checks() if c.ack_hint}
    assert hints == {"failure_alerts", "deadline_alerts", "auto_pause", "sensor_slots"}


def test_the_acknowledgement_demo_dag_shows_every_case():
    from conftest import DAGS, _serialized

    path = DAGS / "demo_acknowledged_ingest.py"
    report = score_dag(_serialized(path.name), Context(source=path.read_text()))
    checks = by_id(report)
    assert checks["catchup"]["status"] == checks["retries"]["status"] == "ack"
    assert checks["catchup"]["ack_reason"].startswith("backfills one file")
    assert "can't be acknowledged" in checks["docs"]["ack_note"]  # not allowed
    assert "add a reason" in checks["retry_alerts"]["ack_note"]  # no reason
    assert report["counts"]["ack"] == 2


@pytest.mark.parametrize("source", ["\ré", "\r�"])
def test_text_that_crashes_tokenize_has_no_acknowledgements(source, dim):
    # Found by fuzz/fuzz_dag_source.py: on Python 3.12, tokenize raises
    # UnicodeDecodeError for a bare "\r" before a non-ASCII character.
    assert acknowledgements(source) == {}
    assert score_dag(dim, Context(source=source))["score"] >= 0


def test_a_credential_pasted_into_an_ack_reason_is_hidden():
    acks = acknowledgements(
        "x = 1  # dagwick: ack retries -- "
        "see postgres://etl:hunter2@db/prod and AKIAABCDEFGHIJKLMNOP\n"
    )
    assert "hunter2" not in acks["retries"]
    assert "AKIAABCDEFGHIJKLMNOP" not in acks["retries"]
    assert "postgres://etl:[hidden]@db/prod" in acks["retries"]


def test_a_long_ack_reason_is_cut_short():
    from dagwick.acknowledge import MAX_REASON

    acks = acknowledgements("x = 1  # dagwick: ack retries -- " + "why " * 200 + "\n")
    assert len(acks["retries"]) == MAX_REASON and acks["retries"].endswith("…")


# --- acks that expire (#106) ----------------------------------------------------

TODAY = date(2027, 3, 1)


def test_reads_an_until_date_off_the_reason():
    acks = ack_comments(
        "# dagwick: ack retries -- waiting on idempotent loader, until 2027-03-01\n"
    )
    assert acks["retries"] == Ack("waiting on idempotent loader", date(2027, 3, 1))


@pytest.mark.parametrize(
    "tail",
    ["until 2027-03-01", ", UNTIL 2027-03-01", "; until 2027-03-01.", "until 2027-03-01  "],
)
def test_until_is_read_with_or_without_punctuation(tail):
    acks = ack_comments(f"# dagwick: ack retries -- not idempotent {tail}\n")
    assert acks["retries"] == Ack("not idempotent", date(2027, 3, 1))


def test_until_without_a_date_stays_in_the_reason():
    acks = ack_comments("# dagwick: ack retries -- no retries until the loader is fixed\n")
    assert acks["retries"] == Ack("no retries until the loader is fixed")


@pytest.mark.parametrize("bad", ["2027-02-30", "2027-3-1", "01/03/2027", "20270301", "Q3-2027"])
def test_an_invalid_until_date_is_kept_as_a_bad_date(bad):
    acks = ack_comments(f"# dagwick: ack retries -- not idempotent, until {bad}\n")
    assert acks["retries"] == Ack("not idempotent", None, (bad,))


def test_several_comments_end_on_the_latest_date_unless_one_has_none():
    dated = (
        "# dagwick: ack retries -- one, until 2027-01-01\n"
        "# dagwick: ack retries -- two, until 2027-06-01\n"
    )
    assert ack_comments(dated)["retries"].until == date(2027, 6, 1)
    assert ack_comments(dated + "# dagwick: ack retries -- three\n")["retries"].until is None
    # A comment without a reason is ignored anyway, so it doesn't remove the end date.
    assert ack_comments(dated + "# dagwick: ack retries\n")["retries"].until == date(2027, 6, 1)


def test_acknowledgements_leaves_out_expired_acks():
    source = "# dagwick: ack retries -- one, until 2027-03-01\n# dagwick: ack catchup -- two\n"
    assert dict(acknowledgements(source, today=TODAY)) == {"retries": "one", "catchup": "two"}
    later = date(2027, 3, 2)
    assert dict(acknowledgements(source, today=later)) == {"catchup": "two"}


def test_an_ack_counts_until_the_end_of_its_date(dim):
    source = "# dagwick: ack retries -- not idempotent, until 2027-03-01\n"
    report = score_dag(dim, Context(source=source, today=TODAY))
    c = by_id(report)["retries"]
    assert c["status"] == "ack" and c["ack_until"] == "2027-03-01"
    assert c["ack_reason"] == "not idempotent" and c["ack_note"] == c["ack_expired"] == ""
    assert report["expired_acks"] == 0


def test_an_expired_ack_counts_again_and_says_so(dim):
    source = "# dagwick: ack retries, catchup -- not idempotent, until 2027-03-01\n"
    before = score_dag(dim, Context(source=PLAIN))
    report = score_dag(dim, Context(source=source, today=date(2027, 3, 2)))
    c = by_id(report)["retries"]
    assert c["status"] == by_id(before)["retries"]["status"] == "fail"
    assert c["ack_expired"] == "2027-03-01" and c["ack_until"] == ""
    assert c["ack_reason"] == "not idempotent"  # kept, so the expired ack can be reviewed
    assert c["ack_note"].startswith("Ack expired on 2027-03-01")
    assert c["fix"] and c["points"] == by_id(before)["retries"]["points"]
    assert report["score"] == before["score"] and report["counts"]["ack"] == 0
    assert report["expired_acks"] == 2

    entry = fleet_entry("dim", False, "", report)
    assert entry["expired_acks"] == 2
    assert "retries" in {i["id"] for i in entry["issues"]}


def test_an_invalid_until_date_warns_and_the_ack_has_no_end(dim):
    source = "# dagwick: ack retries -- not idempotent, until 2027-02-30\n"
    c = by_id(score_dag(dim, Context(source=source, today=date(2099, 1, 1))))["retries"]
    assert c["status"] == "ack" and c["ack_until"] == ""
    assert "'until 2027-02-30' is not a date" in c["ack_note"]


def test_an_expired_ack_on_a_passing_check_changes_nothing(shining):
    source = "# dagwick: ack retries -- not needed, until 2000-01-01\n"
    report = score_dag(shining, Context(source=source))
    assert by_id(report)["retries"]["ack_expired"] == "" and report["expired_acks"] == 0
