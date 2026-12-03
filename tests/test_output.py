"""`dagwick check --format github|sarif`: golden files and the SARIF 2.1.0 schema.

Regenerate the golden files after an intended change with
``DAGWICK_UPDATE_GOLDEN=1 uv run pytest tests/test_output.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

from dagwick import __version__, output
from dagwick.core import Category, registered_checks
from dagwick.lint import Locator

HERE = Path(__file__).parent
GOLDEN = HERE / "golden"
# The official schema, from oasis-tcs/sarif-spec: sarif-2.1/schema/sarif-schema-2.1.0.json
SARIF_SCHEMA = HERE / "schemas" / "sarif-2.1.0.json"
ROOT = Path("/work/repo")
ORDERS = "/work/repo/dags/orders.py"
VENDORED = "/elsewhere/vendored.py"

SOURCES = {
    ORDERS: dedent(
        """\
        from airflow.sdk import DAG
        from airflow.providers.standard.operators.empty import EmptyOperator

        default_args = {"owner": "airflow"}
        PASSWORD = "hunter2"  # noqa: DW701

        with DAG("orders_daily", default_args=default_args, catchup=True):
            EmptyOperator(task_id="extract")
            EmptyOperator(task_id="load")

        with DAG("orders_hourly", schedule="@hourly"):
            EmptyOperator(task_id="ping")
        """
    ),
    VENDORED: 'from airflow.sdk import DAG\n\nDAG("vendored")\n',
}
LOCATORS = {path: Locator(source) for path, source in SOURCES.items()}


def _check(check_id, code, title, status, message="", fix="", items=()):
    return {
        "id": check_id,
        "code": code,
        "title": title,
        "status": status,
        "message": message,
        "fix": fix,
        "items": list(items),
    }


REPORTS = [
    {
        "dag_id": "orders_daily",
        "file": ORDERS,
        "checks": [
            _check("owner", "DW301", "Has an owner", "warn", "Owner is airflow.", "Set a team."),
            _check(
                "retries",
                "DW101",
                "Tasks retry on failure",
                "fail",
                "No task retries.",
                "Set retries in default_args.",
            ),
            _check(
                "naming",
                "DW502",
                "Names are snake_case",
                "warn",
                "1 name isn't snake_case: 50%, a:b.",
                "Rename it.",
                items=["load"],
            ),
            _check("catchup", "DW402", "Catchup is off", "ack", "Acknowledged."),
            _check(
                "hardcoded_secrets",
                "DW701",
                "No secrets in the DAG file",
                "fail",
                "A password is in the file.",
                "Use a Connection.",
                items=["line 5: PASSWORD"],
            ),
        ],
    },
    {
        "dag_id": "orders_hourly",
        "file": ORDERS,
        "checks": [
            _check("docs", "DW302", "Has docs", "fail", "No doc_md.", "Add doc_md."),
            _check("retries", "DW101", "Tasks retry on failure", "pass", "Every task retries."),
        ],
    },
    {
        "dag_id": "vendored",
        "file": VENDORED,
        "checks": [_check("owner", "DW301", "Has an owner", "warn", "Owner is airflow.", "Set.")],
    },
]
ERRORS = {"/work/repo/dags/broken.py": "Traceback...\nRuntimeError: boom\n"}
FIXABLE = {"retries": "unsafe"}
SPECS = {
    "owner": SimpleNamespace(
        why="Someone answers for it.", fix="Set owner.", pack="dagwick", category=Category.OWNERSHIP
    ),
    "retries": SimpleNamespace(
        why="Networks blip.", fix="Set retries.", pack="dagwick", category=Category.RELIABILITY
    ),
    "docs": SimpleNamespace(
        why="People read it.", fix="Add doc_md.", pack="dagwick", category=Category.OWNERSHIP
    ),
    "naming": SimpleNamespace(
        why="Names are read.", fix="Rename.", pack="acme-checks", category=Category.STRUCTURE
    ),
}


def _found(reports=REPORTS):
    return output.problems(reports, LOCATORS, FIXABLE)


def _golden(name: str, actual: str) -> None:
    path = GOLDEN / name
    if os.environ.get("DAGWICK_UPDATE_GOLDEN"):
        path.parent.mkdir(exist_ok=True)
        path.write_text(actual, encoding="utf-8")
    assert actual == path.read_text(encoding="utf-8")


def _sarif(reports=REPORTS, errors=ERRORS, specs=SPECS):
    return output.sarif(reports, _found(reports), errors, ROOT, specs)


def test_github_annotations_match_the_golden_file():
    _golden("github.txt", output.github(_found(), ERRORS, ROOT))


def test_sarif_matches_the_golden_file():
    log = _sarif()
    log["runs"][0]["tool"]["driver"]["version"] = "VERSION"
    _golden("sarif.json", json.dumps(log, indent=2) + "\n")


def test_problems_point_at_lines_and_respect_noqa():
    places = {(p.diagnostic.dag_id, p.diagnostic.code): p.diagnostic.line for p in _found()}
    assert places[("orders_daily", "DW301")] == 4  # the owner key in default_args
    assert places[("orders_daily", "DW502")] == 9  # the task named in the finding
    assert places[("orders_hourly", "DW302")] == 11  # no doc_md: its DAG(...) call
    assert ("orders_daily", "DW701") not in places  # silenced by the noqa comment on line 5
    assert ("orders_daily", "DW402") not in places  # acknowledged, not a problem


def test_github_escapes_workflow_command_syntax():
    lines = output.github(_found(), {}, ROOT).splitlines()
    (naming,) = [line for line in lines if "DW502" in line]
    prefix = "::warning file=dags/orders.py,line=9,col=5,title=Dagwick DW502 (naming)::"
    assert naming.startswith(prefix)
    assert "%0AFix: Rename it." in naming
    unsafe = next(line for line in lines if "DW101" in line)
    assert unsafe.endswith("[dagwick fix --unsafe-fixes]")


def test_nothing_to_report_prints_nothing():
    assert output.github([], {}, ROOT) == ""
    assert _sarif([], {})["runs"][0]["results"] == []


def test_a_file_that_cannot_be_read_points_at_line_1(tmp_path):
    report = {**REPORTS[2], "file": str(tmp_path / "gone.py")}
    (problem,) = output.problems([report], output.locators([report]), {})
    assert (problem.diagnostic.line, problem.diagnostic.col) == (1, 1)


def test_sarif_results_index_their_rules_and_keep_dags_apart():
    run = _sarif()["runs"][0]
    rules = run["tool"]["driver"]["rules"]
    for result in run["results"]:
        assert rules[result["ruleIndex"]]["id"] == result["ruleId"]
    prints = [r["partialFingerprints"]["dagwickFinding/v1"] for r in run["results"][1:]]
    assert len(set(prints)) == len(prints)
    by_dag = {r.get("properties", {}).get("dag_id"): r for r in run["results"]}
    vendored = by_dag["vendored"]
    location = vendored["locations"][0]["physicalLocation"]
    assert location["artifactLocation"] == {"uri": "file:///elsewhere/vendored.py"}
    assert location["region"] == {"startLine": 3, "startColumn": 1}


def _fingerprints(source, check):
    path = "/work/repo/dags/f.py"
    report = {"dag_id": "d", "file": path, "checks": [check]}
    found = output.problems([report], {path: Locator(source)}, {})
    run = output.sarif([report], found, {}, ROOT, {})["runs"][0]
    return [r["partialFingerprints"]["dagwickFinding/v1"] for r in run["results"]]


def test_sarif_fingerprints_ignore_measured_values_and_moved_lines():
    # A changed fingerprint makes code scanning close the alert and open a new one.
    source = 'DAG("d")\n'
    slow = _check("parse_time", "DW201", "Parses fast", "warn", "The file takes 31.2 s to parse.")
    faster = {**slow, "message": "The file takes 30.8 s to parse."}
    assert _fingerprints(source, slow) == _fingerprints(source, faster) == ["d/DW201/"]

    moving = 'START = datetime.now()\nDAG("d", start_date=START)\n'
    moved = "import pendulum\n\n" + moving
    item = "START (datetime.now() on line {n})"
    before = _check("x", "DW104", "Fixed", "fail", "m", items=[f"line 2: {item.format(n=1)}"])
    after = {**before, "items": [f"line 4: {item.format(n=3)}"]}
    assert _fingerprints(moving, before) == _fingerprints(moved, after)


def test_sarif_fingerprints_never_hold_source_code():
    # Code scanning stores the fingerprint, and the line it points at can hold a secret.
    fake_key = "AK" + "IA" + "Q" * 16
    source = f'API_TOKEN = "{fake_key}"\nDAG("d")\n'
    found = ["line 1: AWS access key id", 'line 1: value assigned to "API_TOKEN"']
    check = _check("hardcoded_secrets", "DW701", "No secrets", "fail", "m", items=found)
    prints = _fingerprints(source, check)
    assert prints == ["d/DW701/AWS access key id", 'd/DW701/value assigned to "API_TOKEN"']


def test_sarif_fingerprints_stay_unique_for_identical_lines():
    source = 'x = Variable.get("a")\nx = Variable.get("a")\nDAG("d")\n'
    check = _check("v", "DW203", "No Variable.get", "fail", "2 calls.", items=["line 1", "line 2"])
    prints = _fingerprints(source, check)
    assert len(set(prints)) == 2


def test_sarif_uses_the_real_check_registry():
    specs = {s.id: s for s in registered_checks()}
    log = _sarif(specs=specs)
    driver = log["runs"][0]["tool"]["driver"]
    assert driver["version"] == __version__
    rules = {r["name"]: r for r in driver["rules"]}
    assert rules["retries"]["id"] == "DW101"
    assert rules["retries"]["helpUri"].endswith("docs/checks.md#retries")
    assert rules["retries"]["fullDescription"]["text"]
    assert rules["import_error"]["help"]["text"]


def test_sarif_validates_against_the_2_1_0_schema():
    import jsonschema  # installed with Airflow in the dev environment

    schema = json.loads(SARIF_SCHEMA.read_text(encoding="utf-8"))
    validator = jsonschema.validators.validator_for(schema)(schema)  # the schema is draft-04
    specs = {s.id: s for s in registered_checks()}
    for log in (_sarif(), _sarif(specs=specs), _sarif([], {})):
        validator.validate(log)
