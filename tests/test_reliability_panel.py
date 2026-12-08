"""The Run reliability panel's fixture (#173): a whole ``/reliability`` response.

The UI's panel tests (ui/src/reliability/ReliabilityView.test.tsx) draw this response,
so it must be what the backend returns: regenerate it after an intended change with
``DAGWICK_UPDATE_GOLDEN=1 uv run pytest tests/test_reliability_panel.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from test_critical_path import NOW, at, graph
from test_reliability_data import SECTIONS

from dagwick.reliability import Run, Try, summarise_reliability

FIXTURE = Path(__file__).parent.parent / "ui" / "src" / "reliability" / "fixtures"
RUNS = 10  # enough for a level (5); 9 of 10 succeed: at risk, not unreliable
HALF_DAY = 12 * 3600


@pytest.fixture(scope="module")
def schema():
    import jsonschema

    path = Path(__file__).parent / "schemas" / "reliability.json"
    return jsonschema.Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))


def _try(run, task_id, start, end, n=1, state="success", waited=2.0, **kw):
    return Try(
        run_id=run,
        task_id=task_id,
        try_number=n,
        state=state,
        scheduled=at(start - waited),
        queued=at(start - waited / 2),
        start=at(start),
        end=at(end),
        **kw,
    )


def scenario():
    """extract -> [transform_orders, enrich_geo] -> load -> notify, a run every 12 h.

    transform_orders fails its first try in every run and passes on the retry (Flaky,
    on the critical path). load ran out of retries once, so that run failed (Failing).
    """
    dag = graph(
        extract=[],
        transform_orders=["extract"],
        enrich_geo=["extract"],
        load=["transform_orders", "enrich_geo"],
        notify=["load"],
    )
    runs, tries = [], []
    for k in range(RUNS):
        run = f"scheduled__run_{k}"
        base = -k * HALF_DAY
        failed = k == 3

        def t(task_id, start, end, run=run, base=base, **kw):
            return _try(run, task_id, base + start, base + end, **kw)

        tries += [
            t("extract", 2, 40),
            t("transform_orders", 71, 90, state="failed", waited=30),
            t("transform_orders", 102, 200 + k, n=2),
            t("enrich_geo", 43, 183),
        ]
        if failed:
            tries += [
                t("load", 203 + k, 210 + k, state="failed"),
                t("load", 240 + k, 248 + k, n=2, state="failed"),
            ]
            end = base + 250 + k
        else:
            tries += [t("load", 203 + k, 250 + k), t("notify", 253 + k, 258 + k)]
            end = base + 262 + k
        runs.append(
            Run(
                run,
                "failed" if failed else "success",
                at(base),
                at(end),
                version="v1",
                run_type="scheduled",
                run_after=at(base),
                tasks_finished=4 if failed else 5,
                tasks_retried=2 if failed else 1,
            )
        )
    return runs, tries, dag


def panel():
    runs, tries, dag = scenario()
    return summarise_reliability(
        runs,
        tries,
        dag,
        NOW,
        graph_version="v1",
        freshness={
            "scheduled": True,
            "no_schedule_reason": None,
            "expected_interval_seconds": float(HALF_DAY),
            "stale": False,
        },
        paused=False,
    )


def test_the_panel_fixture_is_what_the_backend_returns(schema):
    found = panel()
    assert set(found) == SECTIONS
    schema.validate(found)
    text = json.dumps(found, indent=2) + "\n"
    fixture = FIXTURE / "reliability-panel.json"
    if os.environ.get("DAGWICK_UPDATE_GOLDEN"):
        fixture.write_text(text, encoding="utf-8")
    assert text == fixture.read_text(encoding="utf-8")


def test_the_panel_fixture_has_every_section_the_panel_draws():
    found = panel()
    assert found["level"]["level"] == "at_risk"  # 90 % succeeded, retries on every run
    assert found["critical_path"]["reason"] is None
    assert found["critical_path"]["path"] == ["extract", "transform_orders", "load", "notify"]
    patterns = {t["task_id"]: t["pattern"] for t in found["retries"]["tasks"]}
    assert patterns == {"load": "failing", "transform_orders": "flaky"}
    assert found["time_lost"]["seconds"] > 0
    assert found["window"]["paused"] is False
    assert found["window"]["runs"] == RUNS  # every run is inside the 30-day window
