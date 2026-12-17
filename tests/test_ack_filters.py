"""Filter by acknowledged checks (#206): status helpers, the API, `dagwick check --only-acks`."""

from __future__ import annotations

import io
import json
from datetime import date
from pathlib import Path
from textwrap import dedent

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from dagwick import Context, api, output
from dagwick.acknowledge import ack_lines
from dagwick.cli import OK, USAGE_ERROR, main
from dagwick.core import (
    ACK_EXPIRED,
    ACKS,
    STATUS_FILTERS,
    check_has_status,
    dag_has_status,
    only_statuses,
    parse_statuses,
    registered_checks,
    score_dag,
)

HERE = Path(__file__).parent
SARIF_SCHEMA = HERE / "schemas" / "sarif-2.1.0.json"

# One ack with an end date that has passed (retries), one that still counts (catchup).
ACKED = "# dagwick: ack retries -- inserts are not idempotent, until 2020-01-01\n" + (
    "# dagwick: ack catchup -- backfills one file per missed day\n"
)


@pytest.fixture(scope="module")
def acked(dim):
    return score_dag(dim, Context(source=ACKED, today=date(2027, 1, 1)))


def ids(report):
    return {c["id"] for c in report["checks"]}


# --- the status helpers ---------------------------------------------------------------


def test_parse_statuses_reads_repeated_and_comma_separated_values():
    assert parse_statuses(["ack", " Fail, warn ", ""]) == {"ack", "fail", "warn"}
    assert parse_statuses(None) == parse_statuses([]) == frozenset()
    assert set(STATUS_FILTERS) == {"pass", "warn", "fail", "skip", "ack", ACK_EXPIRED}


def test_parse_statuses_names_an_unknown_status():
    with pytest.raises(ValueError, match="unknown status acked; use one of"):
        parse_statuses(["ack,acked"])


def test_only_acks_keeps_the_acks_and_the_expired_ones_and_the_score(acked):
    shown = only_statuses(acked, ACKS)
    assert ids(shown) == {"retries", "catchup"}
    assert shown["score"] == acked["score"] and shown["counts"] == acked["counts"]
    assert len(acked["checks"]) > 2  # the report itself is not changed
    assert only_statuses(acked, ()) is acked
    assert ids(only_statuses(acked, {"ack"})) == {"catchup"}
    assert ids(only_statuses(acked, {ACK_EXPIRED})) == {"retries"}


def test_an_expired_ack_also_matches_its_own_status(acked):
    retries = next(c for c in acked["checks"] if c["id"] == "retries")
    assert check_has_status(retries, {"fail"}) and check_has_status(retries, {ACK_EXPIRED})
    assert not check_has_status(retries, {"ack"})


def test_dag_has_status_reads_the_counts_of_a_report_or_fleet_entry(acked, shining):
    entry = api.fleet_entry("dim", False, "", acked)
    for report in (acked, entry):
        assert dag_has_status(report, {"ack"}) and dag_has_status(report, {ACK_EXPIRED})
    plain = api.fleet_entry("shining", False, "", score_dag(shining))
    assert not dag_has_status(plain, ACKS)
    assert dag_has_status(plain, {"pass"})


def test_ack_lines_point_at_the_first_comment_for_each_check():
    source = dedent(
        """\
        x = 1
        # dagwick: ack retries, Catchup -- one
        y = 2  # dagwick: ack retries -- two
        """
    )
    assert dict(ack_lines(source)) == {"retries": 2, "catchup": 2}
    assert dict(ack_lines("x = '''\n")) == {}  # never fails on a broken file


# --- the API --------------------------------------------------------------------------


def test_score_filters_its_checks_by_status(monkeypatch, acked):
    monkeypatch.setattr(api, "_score_by_id", lambda dag_id: acked)
    assert ids(api.score("dim", ["ack,ack_expired"])) == {"retries", "catchup"}
    assert ids(api.score("dim", ["ack"])) == {"catchup"}
    assert api.score("dim") is acked  # no filter: the report as it was


def test_an_unknown_status_is_a_422_that_never_echoes_it(monkeypatch, acked):
    monkeypatch.setattr(api, "_score_by_id", lambda dag_id: acked)
    for status in (["<script>"], ["ack"] * 20):
        with pytest.raises(HTTPException) as err:
            api.score("dim", status)
        assert err.value.status_code == 422
        assert "<script>" not in err.value.detail and "ack_expired" in err.value.detail


def test_the_fleet_keeps_only_the_dags_with_a_matching_check(monkeypatch, acked, shining):
    from airflow.api_fastapi import app as airflow_app
    from airflow.utils import session as airflow_session

    reports = {"dim": acked, "shining": score_dag(shining)}

    class Manager:
        def get_authorized_dag_ids(self, user, method):
            return set(reports)

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, query):
            class Rows:
                def all(self):
                    return [(d, False, "", f"{d}.py") for d in sorted(reports)]

            return Rows()

    monkeypatch.setattr(airflow_app, "get_auth_manager", lambda: Manager())
    monkeypatch.setattr(airflow_session, "create_session", Session)
    monkeypatch.setattr(api, "_dags_per_file", lambda filelocs=None: {})
    monkeypatch.setattr(api, "_file_facts", lambda dag_ids: {})
    monkeypatch.setattr(api, "_fleet_health", lambda dag_ids: {})
    monkeypatch.setattr(api, "_fleet_tags", lambda dag_ids: {})
    monkeypatch.setattr(api, "_typical_runs", lambda dag_ids: {})
    monkeypatch.setattr(api, "_fleet_reliability", lambda dag_ids: {})
    monkeypatch.setattr(api, "_score_by_id", lambda dag_id, *args: reports[dag_id])

    every = api.fleet(user=object())
    assert [d["dag_id"] for d in every["dags"]] == ["dim", "shining"]
    assert [d["dag_id"] for d in api.fleet(user=object(), status=["ack"])["dags"]] == ["dim"]
    expired = api.fleet(user=object(), status=["ack_expired"])["dags"]
    assert [d["dag_id"] for d in expired] == ["dim"]
    assert [d["dag_id"] for d in api.fleet(user=object(), status=["pass"])["dags"]] == [
        "dim",
        "shining",
    ]
    with pytest.raises(HTTPException) as err:
        api.fleet(user=object(), status=["nope"])
    assert err.value.status_code == 422


@pytest.fixture
def http(monkeypatch):
    """A client past Airflow's security checks, which still run."""
    from airflow.api_fastapi.core_api import security
    from airflow.models import DagModel

    class Manager:
        def is_authorized_dag(self, **kwargs):
            return True

    monkeypatch.setattr(security, "get_auth_manager", lambda: Manager())
    monkeypatch.setattr(DagModel, "get_team_name", staticmethod(lambda dag_id: None))
    api.app.dependency_overrides[security.get_user] = lambda: object()
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()


def test_the_status_query_parameter_over_http(http, monkeypatch, acked):
    monkeypatch.setattr(api, "_score_by_id", lambda dag_id: acked)
    got = http.get(
        "/api/score", params=[("dag_id", "dim"), ("status", "ack"), ("status", "ack_expired")]
    )
    assert got.status_code == 200 and ids(got.json()) == {"retries", "catchup"}
    got = http.get("/api/score", params={"dag_id": "dim", "status": "ack"})
    assert ids(got.json()) == {"catchup"}
    assert len(http.get("/api/score", params={"dag_id": "dim"}).json()["checks"]) > 2
    bad = http.get("/api/score", params={"dag_id": "dim", "status": "acked"})
    assert bad.status_code == 422 and "acked" not in bad.text


# --- dagwick check --only-acks ----------------------------------------------------------

DAG_FILE = dedent(
    """\
    from datetime import datetime

    from airflow.providers.standard.operators.empty import EmptyOperator
    from airflow.sdk import DAG

    # dagwick: ack retries -- inserts are not idempotent, until 2020-01-01
    with DAG(
        "ingest",
        start_date=datetime(2024, 1, 1),
        schedule="@daily",
        catchup=True,  # dagwick: ack catchup -- backfills one file per missed day
    ):
        EmptyOperator(task_id="load")
    """
)
PLAIN_DAG = DAG_FILE.replace("ingest", "plain").replace("# dagwick: ack", "# no ack")


@pytest.fixture
def dag_folder(tmp_path, monkeypatch):
    (tmp_path / "ingest.py").write_text(DAG_FILE, encoding="utf-8")
    (tmp_path / "plain.py").write_text(PLAIN_DAG, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    code = main(list(args), out=out, err=err)
    return code, out.getvalue()


def test_only_acks_text(dag_folder):
    code, out = run("check", ".", "--only-acks")
    assert code == OK  # the exit status is the same as without --only-acks
    lines = out.splitlines()
    assert lines[0].endswith("ingest  (ingest.py)")
    assert "plain" not in out  # no ack: left out
    assert lines[1] == (
        "       x Tasks retry on failure: ack expired on 2020-01-01, so it counts again: "
        "inserts are not idempotent (line 6)"
    )
    assert lines[2] == "       ~ No surprise backfills: backfills one file per missed day (line 11)"
    assert lines[-1] == "2 DAGs checked, 1 acknowledged check, 1 expired ack"


def test_only_acks_keeps_the_exit_status_and_shows_why(dag_folder):
    code, out = run("check", ".", "--only-acks", "--min-grade", "A")
    full_code, _ = run("check", ".", "--min-grade", "A")
    assert code == full_code != OK
    assert "plain" in out and "<- below A" in out  # shown, so the failure is explained
    assert out.rstrip().endswith("2 below grade A")


def test_only_acks_json(dag_folder):
    code, out = run("check", ".", "--only-acks", "--format", "json")
    assert code == OK
    data = json.loads(out)
    (dag,) = data["dags"]
    assert dag["dag_id"] == "ingest" and data["import_errors"] == {}
    checks = {c["id"]: c for c in dag["checks"]}
    assert set(checks) == {"retries", "catchup"}
    assert checks["catchup"]["status"] == "ack" and checks["catchup"]["ack_line"] == 11
    assert checks["retries"]["ack_expired"] == "2020-01-01" and checks["retries"]["ack_line"] == 6
    assert checks["retries"]["ack_reason"] == "inserts are not idempotent"
    assert dag["counts"]["fail"] > 0  # the DAG's own counts, not the filtered list's


def test_only_acks_github(dag_folder):
    code, out = run("check", ".", "--only-acks", "--format", "github")
    assert code == OK
    lines = out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith(
        "::error file=ingest.py,line=6,title=Dagwick DW101 (retries) ack expired::"
    )
    assert lines[1] == (
        "::notice file=ingest.py,line=11,title=Dagwick DW402 (catchup) acknowledged::"
        "ingest: acknowledged: backfills one file per missed day"
    )


def test_only_acks_sarif(dag_folder):
    import jsonschema

    code, out = run("check", ".", "--only-acks", "--format", "sarif")
    assert code == OK
    log = json.loads(out)
    schema = json.loads(SARIF_SCHEMA.read_text(encoding="utf-8"))
    jsonschema.validators.validator_for(schema)(schema).validate(log)
    run_ = log["runs"][0]
    by_check = {r["properties"]["check"]: r for r in run_["results"]}
    assert set(by_check) == {"retries", "catchup"}
    acked, expired = by_check["catchup"], by_check["retries"]
    assert acked["level"] == "note"
    assert acked["suppressions"] == [
        {"kind": "inSource", "justification": "backfills one file per missed day"}
    ]
    assert acked["locations"][0]["physicalLocation"]["region"]["startLine"] == 11
    assert expired["level"] == "error" and "suppressions" not in expired
    assert expired["properties"]["ack_expired"] == "2020-01-01"
    for r in run_["results"]:
        assert run_["tool"]["driver"]["rules"][r["ruleIndex"]]["id"] == r["ruleId"]


def test_only_acks_cannot_be_used_with_a_baseline(dag_folder, capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["check", ".", "--only-acks", "--baseline", "b.json"])
    assert exit_.value.code == USAGE_ERROR
    assert "not allowed with argument" in capsys.readouterr().err


def test_ack_entries_without_a_readable_file_fall_back_to_the_check_line(acked):
    found = output.ack_entries([{**acked, "file": "/no/such/file.py"}])
    lines = {a.check["id"]: a.line for a in found}
    assert lines == {
        "catchup": None,
        "retries": next(c["line"] for c in acked["checks"] if c["id"] == "retries"),
    }
    specs = {s.id: s for s in registered_checks()}
    results = output.sarif([acked], [], {}, Path.cwd(), specs, acks=found)["runs"][0]["results"]
    no_line = next(r for r in results if r["properties"]["check"] == "catchup")
    assert "region" not in no_line["locations"][0]["physicalLocation"]


@pytest.mark.parametrize("fmt", ["text", "json", "github", "sarif"])
def test_only_acks_with_static_says_static_mode(dag_folder, fmt):
    """--static --only-acks: the acks read from the source, marked as a static run."""
    code, out = run("check", ".", "--static", "--only-acks", "--format", fmt)
    assert code == OK
    if fmt == "text":
        assert "No surprise backfills: backfills one file per missed day (line 11)" in out
        assert out.rstrip().endswith("(static mode)")
    elif fmt == "json":
        (dag,) = json.loads(out)["dags"]
        assert dag["mode"] == "static"
        assert {c["id"]: c["status"] for c in dag["checks"]}["catchup"] == "ack"
    elif fmt == "github":
        assert (
            "title=Dagwick DW402 (catchup) acknowledged%2C static mode::"
            "ingest: acknowledged: backfills one file per missed day"
        ) in out
    else:
        run_ = json.loads(out)["runs"][0]
        assert run_["properties"]["mode"] == "static"
        by_check = {r["properties"]["check"]: r for r in run_["results"]}
        assert by_check["catchup"]["suppressions"][0]["kind"] == "inSource"
