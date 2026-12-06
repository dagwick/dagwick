"""Findings point at a line of the DAG file (#102)."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest

from dagwick import core
from dagwick.core import Category, Context, Finding, Status, check, score_dag
from dagwick.lint import Locator, diagnostics
from dagwick.settings import Scoring

DAGS = Path(__file__).parent.parent / "dev" / "dags"
AVERAGE = (DAGS / "demo_average_pipeline.py").read_text(encoding="utf-8")


def _checks(report):
    return {c["id"]: c for c in report["checks"]}


def test_builtin_checks_get_lines_from_the_source(average):
    checks = _checks(score_dag(average, Context(source=AVERAGE), Scoring()))
    # A DAG setting that is missing points at the DAG(...) call.
    assert checks["dagrun_timeout"]["status"] in ("fail", "warn")
    assert checks["dagrun_timeout"]["line"] == 9
    # A task-level problem points at the first affected task in the file.
    assert sorted(checks["execution_timeout"]["items"]) == ["done", "start"]
    assert checks["execution_timeout"]["line"] == 17
    # snake_case: SyncData is defined on line 18.
    assert checks["naming"]["line"] == 18


def test_line_matches_what_dagwick_check_prints(average):
    report = score_dag(average, Context(source=AVERAGE), Scoring())
    report["file"] = "dags/demo_average_pipeline.py"
    first: dict[str, int] = {}
    for d in diagnostics(report, Locator(AVERAGE), {}):
        first[d.check_id] = min(d.line, first.get(d.check_id, d.line))
    for c in report["checks"]:
        if c["status"] in ("fail", "warn"):
            assert c["line"] == first[c["id"]], c["id"]


def test_passing_checks_and_unknown_source_have_no_line(average):
    with_source = _checks(score_dag(average, Context(source=AVERAGE), Scoring()))
    assert all(c["line"] is None for c in with_source.values() if c["status"] == "pass")
    without = score_dag(average, Context(), Scoring())
    assert all(c["line"] is None for c in without["checks"])


class FakeDag:
    dag_id = "fake"
    tasks: ClassVar[list] = []


SOURCE = "from airflow.sdk import DAG\n\nwith DAG(dag_id='fake'):\n    pass\n\nX = 1\n"


@pytest.fixture
def isolated_registry(monkeypatch):
    monkeypatch.setattr(core, "_REGISTRY", {})
    monkeypatch.setattr(core, "_plugins_loaded", True)
    monkeypatch.setattr(core, "registered_checks", lambda: list(core._REGISTRY.values()))


def test_a_pack_can_name_its_line(isolated_registry):
    @check(id="pack_x", title="X", category=Category.STRUCTURE, weight=5, fix="Remove X.")
    def pack_x(dag):
        return Finding(Status.FAIL, "X is set.", line=6)

    report = score_dag(FakeDag(), Context(source=SOURCE), Scoring())
    assert _checks(report)["pack_x"]["line"] == 6
    report["file"] = "dags/fake.py"
    (d,) = diagnostics(report, Locator(SOURCE), {})
    assert (d.line, d.col) == (6, 1)


def test_a_pack_without_a_line_still_gets_one(isolated_registry):
    @check(id="pack_y", title="Y", category=Category.STRUCTURE, weight=5, fix="Fix Y.")
    def pack_y(dag):
        return Finding(Status.WARN, "Y.")

    report = score_dag(FakeDag(), Context(source=SOURCE), Scoring())
    assert _checks(report)["pack_y"]["line"] == 3  # the DAG(...) call


@pytest.mark.parametrize("bad", [0, -2, True, "6", 6.0])
def test_unusable_lines_are_ignored(isolated_registry, bad):
    @check(id="pack_z", title="Z", category=Category.STRUCTURE, weight=5, fix="Fix Z.")
    def pack_z(dag):
        return Finding(Status.FAIL, "Z.", line=bad)

    with_source = score_dag(FakeDag(), Context(source=SOURCE), Scoring())
    assert _checks(with_source)["pack_z"]["line"] == 3
    without = score_dag(FakeDag(), Context(), Scoring())
    assert _checks(without)["pack_z"]["line"] is None
    assert _checks(without)["pack_z"]["status"] == "fail"


def test_existing_packs_keep_working(isolated_registry):
    @check(id="old", title="Old", category=Category.STRUCTURE, weight=5, fix="")
    def old(dag):
        return Finding(Status.PASS, "fine", ())

    assert _checks(score_dag(FakeDag(), Context(source=SOURCE), Scoring()))["old"]["line"] is None
