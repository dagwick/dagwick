from __future__ import annotations

import io
import json
from textwrap import dedent

import pytest
from conftest import DAGS

from dagwick.cli import BELOW_GRADE, LOAD_ERROR, OK, below, main


def run(*args):
    out = io.StringIO()
    code = main(list(args), out=out)
    return code, out.getvalue()


def checks(report):
    return {c["id"]: c for c in report["checks"]}


@pytest.mark.parametrize(
    ("grade", "minimum", "result"),
    [("A", "C", False), ("C", "C", False), ("D", "C", True), ("F", "A", True), ("F", None, False)],
)
def test_below(grade, minimum, result):
    assert below(grade, minimum) is result


def test_folder_report_and_exit_code_follow_the_minimum_grade():
    code, out = run("check", str(DAGS), "--min-grade", "c")
    assert code == BELOW_GRADE
    assert "DemoLegacyJob" in out and "<- below C" in out
    assert out.strip().splitlines()[-1].endswith("below grade C")

    code, out = run("check", str(DAGS))
    assert code == OK
    assert "below" not in out.strip().splitlines()[-1]


def test_single_file_that_meets_the_grade():
    code, out = run("check", str(DAGS / "demo_shining_pipeline.py"), "--min-grade", "A")
    assert code == OK
    assert out.splitlines()[0].startswith("A  100.0  demo_shining_pipeline")
    assert out.strip().endswith("1 DAG checked, 0 below grade A")


def test_json_report_includes_file_and_source_based_checks():
    code, out = run("check", str(DAGS / "demo_shining_pipeline.py"), "--json")
    assert code == OK
    data = json.loads(out)
    (report,) = data["dags"]
    assert data["import_errors"] == {}
    assert report["file"].endswith("demo_shining_pipeline.py")
    c = checks(report)
    assert c["parse_time"]["status"] == "pass"
    assert c["parse_time_variables"]["status"] == "pass"
    assert c["hardcoded_secrets"]["status"] == "pass"
    assert c["file_name"]["status"] == "pass"


def test_import_errors_are_reported_and_exit_with_2(tmp_path):
    (tmp_path / "broken_dag.py").write_text(
        "from airflow.sdk import DAG\nraise RuntimeError('boom')\n"
    )
    code, out = run("check", str(tmp_path))
    assert code == LOAD_ERROR
    assert "ERROR" in out and "broken_dag.py" in out and "boom" in out
    assert "1 file failed to load" in out


def test_paths_read_as_given_when_the_folder_is_relative(tmp_path, monkeypatch):
    # Airflow 3.4 joins a relative DAG folder to an import error's path twice
    # (dags/dags/broken_dag.py), so the file it names doesn't exist.
    dags = tmp_path / "dags"
    dags.mkdir()
    (dags / "broken_dag.py").write_text("from airflow.sdk import DAG\nraise RuntimeError('boom')\n")
    (dags / "demo_shining_pipeline.py").write_text((DAGS / "demo_shining_pipeline.py").read_text())
    monkeypatch.chdir(tmp_path)
    code, out = run("check", "dags/")
    assert code == LOAD_ERROR
    assert out.startswith("ERROR  dags/broken_dag.py\n")
    assert "  demo_shining_pipeline  (dags/demo_shining_pipeline.py)" in out

    code, out = run("check", "dags", "--format", "github")
    assert out.startswith("::error file=dags/broken_dag.py,")


def test_missing_path_is_a_usage_error(tmp_path):
    with pytest.raises(SystemExit) as err:
        run("check", str(tmp_path / "nope.py"))
    assert err.value.code == 2


def test_acknowledgements_in_the_file_are_honoured(tmp_path):
    (tmp_path / "backfill_dag.py").write_text(
        dedent(
            """
            # dagwick: ack catchup -- backfills daily files after outages
            from datetime import datetime

            from airflow.providers.standard.operators.empty import EmptyOperator
            from airflow.sdk import DAG

            with DAG(
                "backfill_dag", schedule="@daily", catchup=True, start_date=datetime(2026, 1, 1)
            ):
                EmptyOperator(task_id="load")
            """
        )
    )
    _code, out = run("check", str(tmp_path), "--json")
    (report,) = json.loads(out)["dags"]
    assert checks(report)["catchup"]["status"] == "ack"


def test_dag_code_output_does_not_corrupt_json(tmp_path, capsys):
    (tmp_path / "noisy_dag.py").write_text(
        dedent(
            """
            from airflow.providers.standard.operators.empty import EmptyOperator
            from airflow.sdk import DAG

            print("hello from the DAG file")
            with DAG("noisy_dag", schedule=None):
                EmptyOperator(task_id="t")
            """
        )
    )
    _code, out = run("check", str(tmp_path), "--json")
    assert json.loads(out)["dags"][0]["dag_id"] == "noisy_dag"
    assert "hello from the DAG file" in capsys.readouterr().err


def test_version_flag(capsys):
    from dagwick import __version__

    with pytest.raises(SystemExit):
        main(["--version"])
    assert capsys.readouterr().out.strip() == f"dagwick {__version__}"


def test_check_command_uses_the_dagwick_settings(monkeypatch):
    path = str(DAGS / "demo_shining_pipeline.py")
    monkeypatch.delenv("AIRFLOW__DAGWICK__GRADES", raising=False)
    monkeypatch.setenv("AIRFLOW__DAGWICK__DISABLED_CHECKS", "tags")
    monkeypatch.setenv("AIRFLOW__DAGWICK__WEIGHTS", "retries:40")
    code, out = run("check", path, "--json")
    (report,) = json.loads(out)["dags"]
    assert "tags" not in checks(report)
    assert checks(report)["retries"]["weight"] == 40

    monkeypatch.setenv("AIRFLOW__DAGWICK__GRADES", "A:100.1")  # invalid: defaults apply
    code, _ = run("check", path, "--min-grade", "A")
    assert code == OK


def test_dispute_hint_goes_to_stderr_only_when_a_check_is_flagged():
    out, err = io.StringIO(), io.StringIO()
    main(["check", str(DAGS)], out=out, err=err)
    assert "issues/new?template=dispute.yml" in err.getvalue()
    assert "dispute" not in out.getvalue()

    out, err = io.StringIO(), io.StringIO()
    main(["check", str(DAGS / "demo_shining_pipeline.py")], out=out, err=err)
    assert err.getvalue() == ""


def test_dispute_hint_stays_out_of_json_output():
    out, err = io.StringIO(), io.StringIO()
    main(["check", str(DAGS), "--json"], out=out, err=err)
    json.loads(out.getvalue())
    assert err.getvalue() == ""


def test_check_packs_do_not_trigger_the_dispute_hint():
    from dagwick.cli import flagged

    pack = {"checks": [{"status": "fail", "pack": "acme-checks"}]}
    builtin = {"checks": [{"status": "warn", "pack": "dagwick"}]}
    assert not flagged([pack])
    assert flagged([pack, builtin])


def test_format_json_is_an_alias_for_json():
    path = str(DAGS / "demo_shining_pipeline.py")
    assert run("check", path, "--format", "json") == run("check", path, "--json")


def test_json_and_another_format_are_a_usage_error():
    with pytest.raises(SystemExit) as err:
        run("check", str(DAGS), "--json", "--format", "sarif")
    assert err.value.code == 2


def test_github_format_annotates_findings_relative_to_the_working_folder(monkeypatch):
    monkeypatch.chdir(DAGS.parent.parent)
    out, err = io.StringIO(), io.StringIO()
    code = main(["check", "dev/dags", "--format", "github", "--min-grade", "C"], out=out, err=err)
    assert code == BELOW_GRADE  # the exit code follows --min-grade as in text output
    lines = out.getvalue().splitlines()
    assert lines and all(line.startswith(("::error ", "::warning ")) for line in lines)
    assert any("file=dev/dags/demo_average_pipeline.py," in line for line in lines)
    assert err.getvalue() == ""  # no dispute hint in machine output


def test_sarif_format_lists_findings_and_import_errors(tmp_path, monkeypatch):
    (tmp_path / "broken_dag.py").write_text(
        "from airflow.sdk import DAG\nraise RuntimeError('boom')\n"
    )
    (tmp_path / "ok_dag.py").write_text((DAGS / "demo_average_pipeline.py").read_text())
    monkeypatch.chdir(tmp_path)
    code, out = run("check", ".", "--format", "sarif")
    assert code == LOAD_ERROR
    (sarif_run,) = json.loads(out)["runs"]
    uris = {
        r["ruleId"]: r["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        for r in sarif_run["results"]
    }
    assert uris.pop("import_error") == "broken_dag.py"
    assert uris and set(uris.values()) == {"ok_dag.py"}


@pytest.mark.parametrize("fmt", ["text", "json", "github", "sarif"])
def test_no_output_format_shows_the_value_of_a_secret(tmp_path, monkeypatch, fmt):
    fake_key = "AK" + "IA" + "Q" * 16
    (tmp_path / "leaky_dag.py").write_text(
        dedent(
            f"""
            from datetime import datetime

            from airflow.providers.standard.operators.empty import EmptyOperator
            from airflow.sdk import DAG

            API_TOKEN = "{fake_key}"

            with DAG("leaky_dag", schedule=None, start_date=datetime(2026, 1, 1)):
                EmptyOperator(task_id="load")
            """
        )
    )
    monkeypatch.chdir(tmp_path)
    _code, out = run("check", ".", "--format", fmt)
    assert "AWS access key id" in out  # the problem is reported ...
    assert fake_key not in out  # ... but never its value


def test_text_output_says_when_an_ack_expired_or_has_a_bad_date():
    from dagwick.cli import render

    def check(**over):
        base = {"id": "x", "title": "T", "status": "pass", "fix": "do it", "items": []}
        return {**base, **over}

    report = {
        "dag_id": "d",
        "file": "d.py",
        "score": 50.0,
        "grade": "D",
        "expired_acks": 1,
        "checks": [
            check(id="retries", title="Tasks retry", status="fail", ack_expired="2027-03-01"),
            check(
                id="catchup", title="Backfills", status="ack", ack_note="'until x1' is not a date"
            ),
        ],
    }
    out = io.StringIO()
    render([report], {}, None, out)
    text = out.getvalue()
    assert "x Tasks retry: do it" in text and "(ack expired on 2027-03-01)" in text
    assert "~ Backfills: 'until x1' is not a date" in text
    assert text.rstrip().endswith("1 DAG checked, 1 expired ack")
