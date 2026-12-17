"""Run reliability on real runs of the demo DAG (#174): ``golden/reliability_demo.json``.

``dev/dags/demo_reliability.py`` misbehaves on purpose; its runs in the local sandbox
were saved with ``scripts/reliability_fixture.py capture``. The whole response must
stay what ``ui/src/reliability/fixtures/reliability-demo.json`` says (the UI's panel
tests draw it): after an intended change, rewrite it with
``uv run python scripts/reliability_fixture.py expect`` and check the diff. The tests
below say what each pattern of the demo must look like, whatever the exact numbers.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_path = Path(__file__).parents[1] / "scripts" / "reliability_fixture.py"
_spec = importlib.util.spec_from_file_location("reliability_fixture", _path)
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)


@pytest.fixture(scope="module")
def response():
    return fixture.expected()


@pytest.fixture(scope="module")
def schema():
    import jsonschema  # installed with Airflow in the dev environment

    path = Path(__file__).parent / "schemas" / "reliability.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    return jsonschema.validators.validator_for(document)(document)


def test_the_response_is_the_expected_one(response, schema):
    schema.validate(response)
    expected = json.loads(fixture.EXPECTED.read_text(encoding="utf-8"))
    assert json.loads(json.dumps(response)) == expected


def test_the_fixture_round_trips():
    records = fixture.load()
    data = json.loads(fixture.FIXTURE.read_text(encoding="utf-8"))
    again = fixture.dump(records, data["airflow"])
    assert again == data


def test_enough_runs_of_every_kind(response):
    records = fixture.load()
    states = [r.state for r in records.runs]
    assert len(states) >= 40
    assert "failed" in states and "success" in states
    assert response["level"]["level"] in ("at_risk", "unreliable")


def test_the_flaky_task_is_flaky_and_the_failing_one_failing(response):
    patterns = {t["task_id"]: t["pattern"] for t in response["retries"]["tasks"]}
    assert patterns["ingest.fetch_api"] == "flaky"
    assert patterns["publish"] == "failing"


def test_the_long_report_is_off_the_critical_path(response):
    path = response["critical_path"]
    assert "build_report" not in path["path"]
    assert "transform_orders" in path["path"]
    report = next(t for t in path["tasks"] if t["task_id"] == "build_report")
    assert report["slack"] > 0
    assert path["takeaway"]["kind"] == "longest_off_path"


def test_the_pool_makes_a_load_wait(response):
    lost = response["time_lost"]
    assert lost["reason"] is None
    assert lost["breakdown"]["scheduling"] + lost["breakdown"]["queue"] > 0


def test_the_mapped_task_and_the_group(response):
    tasks = {t["task_id"]: t for t in response["critical_path"]["tasks"]}
    assert tasks["score_partition"]["mapped"] == 5
    assert tasks["ingest.fetch_api"]["group"] == "ingest"


def test_drift_puts_the_slowdown_on_the_task_that_slowed_down(response):
    # transform_orders sleeps STEP_SECONDS (10 s) longer after STEP_AFTER (20) runs.
    drift = response["drift"]
    assert drift["reason"] is None
    assert drift["periods"]["kind"] == "runs"  # every run is in the last hour
    assert 8 <= drift["change_seconds"] <= 12
    top = drift["rows"][0]
    assert (top["kind"], top["task_id"]) == ("task", "transform_orders")
    assert 8 <= top["seconds"] <= 12
    assert drift["takeaway"]["task_id"] == "transform_orders"
    assert round(sum(r["seconds"] for r in drift["rows"]), 1) == drift["change_seconds"]
