"""Static mode in every output format, in baselines and in the pre-commit hooks (#196).

A static A and a full A are not the same thing, so each output says which one it is.
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from textwrap import dedent

import pytest
from conftest import needs_airflow

from dagwick import baseline, cli
from dagwick.baseline import Baseline, BaselineError

HERE = Path(__file__).parent
ROOT = HERE.parent
BASELINE = "dagwick-baseline.json"
# Full mode needs Airflow 3.1+: CI also runs these tests without Airflow and on Airflow 2.
MODES = [(("--static",), "static"), pytest.param((), "full", marks=needs_airflow)]

SALES = """\
from datetime import datetime

from airflow.providers.standard.operators.empty import EmptyOperator
from airflow.sdk import DAG

with DAG("sales", start_date=datetime(2026, 1, 1), schedule="@daily", catchup=False):
    extract = EmptyOperator(task_id="extract")
    load = EmptyOperator(task_id="load")
    extract >> load
"""


@pytest.fixture(autouse=True)
def no_airflow_cfg(tmp_path_factory, monkeypatch):
    """Static mode reads $AIRFLOW_HOME/airflow.cfg: point it at an empty folder."""
    monkeypatch.setenv("AIRFLOW_HOME", str(tmp_path_factory.mktemp("airflow_home")))
    for option in ("DISABLED_CHECKS", "WEIGHTS", "GRADES"):
        monkeypatch.delenv(f"AIRFLOW__DAGWICK__{option}", raising=False)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags" / "sales.py").write_text(SALES)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture(scope="module")
def check_schema():
    # Installed with Airflow in the dev environment; CI installs it without Airflow too.
    jsonschema = pytest.importorskip("jsonschema")

    document = json.loads((HERE / "schemas" / "check.json").read_text(encoding="utf-8"))
    validator = jsonschema.validators.validator_for(document)
    validator.check_schema(document)
    return validator(document)


@pytest.fixture(scope="module")
def sarif_schema():
    jsonschema = pytest.importorskip("jsonschema")

    schema = json.loads((HERE / "schemas" / "sarif-2.1.0.json").read_text(encoding="utf-8"))
    return jsonschema.validators.validator_for(schema)(schema)


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["check", *args], out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def no_dag_loading(monkeypatch):
    def load(paths):
        pytest.fail("the DAG files were loaded")

    monkeypatch.setattr(cli, "load", load)


# --- the reports ------------------------------------------------------------------------


def _report(*statuses: str) -> dict:
    return {"dag_id": "d", "checks": [{"status": s} for s in statuses]}


def test_a_check_ran_unless_it_was_skipped():
    (report,) = cli.with_mode([_report("pass", "fail", "warn", "ack", "skip", "skip")], "static")
    assert (report["mode"], report["checks_run"], report["checks_total"]) == ("static", 4, 6)
    assert cli.with_mode([], "full") == []


# --- text -------------------------------------------------------------------------------


def test_text_says_static_and_how_many_checks_ran(repo):
    code, out, _err = run("--static", "dags")
    assert code == cli.OK
    data = json.loads(run("--static", "dags", "--json")[1])["dags"][0]
    ran, total = data["checks_run"], data["checks_total"]
    assert 0 < ran < total
    line = next(line for line in out.splitlines() if "  sales  (" in line)
    assert re.fullmatch(
        r"[A-F] +\d+\.\d  sales  \(dags/sales\.py\)  static, \d+ of \d+ checks", line
    )
    assert line.endswith(f"  static, {ran} of {total} checks")
    assert out.splitlines()[-1] == "1 DAG checked (static mode)"


def test_text_puts_the_below_grade_flag_after_the_mode(repo):
    code, out, _err = run("--static", "dags", "--min-grade", "A")
    assert code == cli.BELOW_GRADE  # sales has no failure alerts, tags, docs or timeout
    line = next(line for line in out.splitlines() if "  sales  (" in line)
    assert re.search(r"  static, \d+ of \d+ checks  <- below A$", line)
    assert out.splitlines()[-1] == "1 DAG checked, 1 below grade A (static mode)"


def test_a_static_run_without_dags_still_says_static(tmp_path):
    (tmp_path / "helpers.py").write_text("x = 1\n")
    code, out, _err = run("--static", str(tmp_path))
    assert code == cli.OK
    assert out.splitlines()[-1] == "0 DAGs checked (static mode)"


@needs_airflow
def test_full_mode_text_is_unchanged(repo):
    code, out, _err = run("dags")
    assert code == cli.OK
    assert "static" not in out
    line = next(line for line in out.splitlines() if "  sales  (" in line)
    assert re.fullmatch(r"[A-F] +\d+\.\d  sales  \(dags/sales\.py\)", line)
    assert out.splitlines()[-1] == "1 DAG checked"


# --- JSON -------------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "mode"), MODES)
def test_json_has_the_mode_and_the_checks_run(repo, check_schema, args, mode):
    code, out, _err = run(*args, "dags", "--json")
    assert code == cli.OK
    data = json.loads(out)
    check_schema.validate(data)
    (report,) = data["dags"]
    assert report["mode"] == mode
    assert report["checks_total"] == len(report["checks"])
    assert report["checks_run"] == sum(c["status"] != "skip" for c in report["checks"])
    assert ("no_dag_found" in data) is (mode == "static")


@pytest.mark.parametrize("args", [("--static",), pytest.param((), marks=needs_airflow)])
def test_json_with_a_baseline_matches_the_schema(repo, check_schema, args):
    assert run(*args, "dags", "--write-baseline", BASELINE)[0] == cli.OK
    Path("dags/sales.py").write_text(SALES.replace('"load"', '"Load-Step"'))
    _code, out, _err = run(*args, "dags", "--baseline", BASELINE, "--json")
    data = json.loads(out)
    check_schema.validate(data)
    assert data["baseline"]["new"], "renaming a task to a bad name is a new problem"


def test_the_schema_rejects_a_report_without_a_mode(repo, check_schema):
    jsonschema = pytest.importorskip("jsonschema")

    data = json.loads(run("--static", "dags", "--json")[1])
    del data["dags"][0]["mode"]
    with pytest.raises(jsonschema.ValidationError):
        check_schema.validate(data)


# --- github and SARIF -------------------------------------------------------------------


def _titles(text: str) -> list[str]:
    return re.findall(r"title=([^:]*)::", text)


def test_github_titles_say_static_mode(repo):
    Path("dags/broken.py").write_text("from airflow.sdk import DAG\nDAG('x'\n")
    code, out, _err = run("--static", "dags", "--format", "github")
    assert code == cli.LOAD_ERROR
    titles = _titles(out)
    assert "Dagwick%3A import error%2C static mode" in titles
    assert any(re.fullmatch(r"Dagwick DW\d+ \(\w+\)%2C static mode", t) for t in titles)
    assert all(t.endswith("%2C static mode") for t in titles)


@needs_airflow
def test_github_titles_in_full_mode_are_unchanged(repo):
    _code, out, _err = run("dags", "--format", "github")
    titles = _titles(out)
    assert titles and not any("static" in t for t in titles)


@needs_airflow
def test_sarif_run_says_static_mode_and_keeps_the_rule_codes(repo, sarif_schema):
    _code, static_out, _err = run("--static", "dags", "--format", "sarif")
    _code, full_out, _err = run("dags", "--format", "sarif")
    static_log, full_log = json.loads(static_out), json.loads(full_out)
    sarif_schema.validate(static_log)
    (static_run,), (full_run,) = static_log["runs"], full_log["runs"]
    assert static_run["properties"]["mode"] == "static"
    assert "--static" in static_run["properties"]["note"]
    assert "properties" not in full_run
    full_rules = {r["id"]: r["name"] for r in full_run["tool"]["driver"]["rules"]}
    for rule in static_run["tool"]["driver"]["rules"]:
        assert full_rules[rule["id"]] == rule["name"]
    ids = {r["ruleId"] for r in static_run["results"]}
    assert ids and all(re.fullmatch(r"DW\d+", i) for i in ids)


# --- baselines --------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "mode"), MODES)
def test_the_baseline_records_the_mode(repo, args, mode):
    assert run(*args, "dags", "--write-baseline", BASELINE)[0] == cli.OK
    assert json.loads(Path(BASELINE).read_text())["mode"] == mode
    assert run(*args, "dags", "--baseline", BASELINE)[0] == cli.OK
    # Updating it keeps the mode.
    assert run(*args, "dags", "--write-baseline", BASELINE)[0] == cli.OK
    assert json.loads(Path(BASELINE).read_text())["mode"] == mode


@pytest.mark.parametrize(
    ("written_with", "checked_with", "hint"),
    [
        pytest.param((), ("--static",), "run without --static", marks=needs_airflow),
        (("--static",), (), "run with --static"),
    ],
)
def test_comparing_static_and_full_exits_2(repo, monkeypatch, written_with, checked_with, hint):
    assert run(*written_with, "dags", "--write-baseline", BASELINE)[0] == cli.OK
    no_dag_loading(monkeypatch)  # the mismatch shows before the DAG files load
    for fmt in ("text", "json", "github", "sarif"):
        code, out, err = run(*checked_with, "dags", "--baseline", BASELINE, "--format", fmt)
        assert code == cli.USAGE_ERROR
        assert out == ""
        assert err.startswith(f"dagwick: {BASELINE} was written by a ")
        assert "can't share a baseline" in err and hint in err


@pytest.mark.parametrize(
    ("written_with", "checked_with"),
    [pytest.param((), ("--static",), marks=needs_airflow), (("--static",), ())],
)
def test_write_baseline_does_not_mix_modes(repo, monkeypatch, written_with, checked_with):
    assert run(*written_with, "dags", "--write-baseline", BASELINE)[0] == cli.OK
    before = Path(BASELINE).read_text()
    no_dag_loading(monkeypatch)
    code, _out, err = run(*checked_with, "dags", "--write-baseline", BASELINE)
    assert code == cli.USAGE_ERROR
    assert "can't share a baseline" in err
    assert Path(BASELINE).read_text() == before


def test_a_baseline_without_a_mode_is_from_a_full_run(repo, monkeypatch):
    Path(BASELINE).write_text('{"version": 1, "problems": []}')
    assert baseline.read(Path(BASELINE)).mode == baseline.FULL
    no_dag_loading(monkeypatch)
    code, _out, err = run("--static", "dags", "--baseline", BASELINE)
    assert code == cli.USAGE_ERROR
    assert "written by a full run (without --static), but this is a static run" in err


@pytest.mark.parametrize("mode", ['"partial"', "1", "null"])
def test_an_unknown_mode_is_not_read(tmp_path, mode):
    text = f'{{"version": 1, "mode": {mode}, "problems": []}}'
    with pytest.raises(BaselineError, match='has a "mode" that is not "full" or "static"'):
        baseline.loads(text, tmp_path)


def test_the_mode_survives_writing_and_reading(tmp_path):
    static_baseline = Baseline(mode=baseline.STATIC)
    text = baseline.dumps(static_baseline, tmp_path)
    assert '\n  "mode": "static",\n' in text
    assert baseline.loads(text, tmp_path) == static_baseline
    updated = baseline.update(Baseline(), static_baseline, baseline.Scope.of([], [], []))
    assert updated.mode == baseline.STATIC


def test_mismatch_is_none_when_the_modes_match():
    assert baseline.mismatch(Baseline(), baseline.FULL, "b.json") is None
    assert baseline.mismatch(Baseline(mode=baseline.STATIC), baseline.STATIC, "b.json") is None


# --- pre-commit -------------------------------------------------------------------------


def _hooks() -> dict[str, str]:
    text = (ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
    return {block.partition("\n")[0].strip(): block for block in text.split("- id: ")[1:]}


def test_the_static_hook_installs_dagwick_and_needs_no_airflow():
    hook = _hooks()["dagwick-static"]
    assert re.search(r"^\s*entry: dagwick check --static$", hook, re.MULTILINE)
    assert re.search(r"^\s*language: python$", hook, re.MULTILINE)
    assert re.search(r"^\s*types: \[python\]$", hook, re.MULTILINE)


def test_the_system_hook_is_unchanged():
    hook = _hooks()["dagwick"]
    assert re.search(r"^\s*entry: dagwick check$", hook, re.MULTILINE)
    assert re.search(r"^\s*language: system$", hook, re.MULTILINE)
    assert dedent(hook).count("--static") == 0
