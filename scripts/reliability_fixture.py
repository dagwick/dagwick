"""Save a DAG's real runs from the local sandbox as a golden fixture for Run reliability.

Usage (#174):

    # 1. Let demo_reliability run about 40 times in the sandbox (./dev/run.sh), then,
    #    with the sandbox's AIRFLOW_HOME:
    AIRFLOW_HOME=dev/airflow_home uv run python scripts/reliability_fixture.py capture
    # 2. Write the expected /reliability response for it (also after a deliberate
    #    change to what a section returns):
    uv run python scripts/reliability_fixture.py expect

``capture`` reads the runs, tries and task graphs exactly as the ``/reliability``
endpoint does (``read_reliability``, read-only) and writes them to FIXTURE with run ids
and DAG versions anonymised (``run_01``, ``v1``: oldest first). Times are kept: they are
what the sections measure. ``expect`` summarises the fixture with the default
thresholds and writes EXPECTED, which ``tests/test_reliability_golden.py`` compares
with and the UI's panel tests draw. ``load`` reads the fixture back as ``Records``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "golden" / "reliability_demo.json"
# The response for it, where the UI's tests can import it too (they draw the panel).
EXPECTED = ROOT / "ui" / "src" / "reliability" / "fixtures" / "reliability-demo.json"
DAG_ID = "demo_reliability"
ABOUT = (
    "Real runs of dev/dags/demo_reliability.py in the local sandbox (#174): a flaky task "
    "(ingest.fetch_api), a failing one (publish), one that slows down after 20 runs "
    "(transform_orders), a long task off the critical path (build_report), two tasks "
    "queueing on a one-slot pool (ingest.load_*), a mapped task and a task group. Run "
    "ids and DAG versions are anonymised; times are real. Written by "
    "scripts/reliability_fixture.py capture."
)
_TIMES = ("start", "end", "queued", "run_after", "scheduled", "first_poke")


def _when(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _plain(record: Any, names: dict[str, str], versions: dict[str, str]) -> dict[str, Any]:
    """A Run or Try as JSON, with its run id and version anonymised. Fields left at
    their default are dropped, to keep the file short."""
    out = {}
    blank = ("", "", 0, None) if hasattr(record, "try_number") else ("", "")
    defaults = type(record)(*blank)
    for key, value in asdict(record).items():
        if value == getattr(defaults, key) and key not in ("run_id", "state", "task_id"):
            continue
        if key == "run_id":
            value = names[value]
        elif key == "version" and value is not None:
            value = versions[value]
        elif key in _TIMES and value is not None:
            value = value.isoformat()
        out[key] = value
    return out


def _graph(graph: Any) -> dict[str, Any]:
    return {
        "upstream": {t: sorted(u) for t, u in sorted(graph.upstream.items())},
        "groups": dict(sorted(graph.groups.items())),
        "setup": sorted(graph.setup),
        "teardown": sorted(graph.teardown),
    }


def dump(records: Any, airflow: str) -> dict[str, Any]:
    """``Records`` as a JSON fixture, anonymised."""
    oldest = sorted(records.runs, key=lambda r: (r.end or r.start or records.now, r.run_id))
    names = {r.run_id: f"run_{i:02d}" for i, r in enumerate(oldest, 1)}
    versions: dict[str, str] = {}
    for v in [r.version for r in oldest] + [records.graph_version, *records.graphs]:
        if v is not None and v not in versions:
            versions[v] = f"v{len(versions) + 1}"
    return {
        "about": ABOUT,
        "airflow": airflow,
        "dag_id": DAG_ID,
        "now": records.now.isoformat(),
        "graph_version": versions.get(records.graph_version),
        "paused": records.paused,
        "freshness": records.freshness,
        "pools": dict(records.pools),
        "limits": asdict(records.limits),
        "graph": _graph(records.graph),
        "graphs": {versions[v]: _graph(g) for v, g in records.graphs.items()},
        "runs": [_plain(r, names, versions) for r in oldest],
        "tries": [
            _plain(t, names, versions)
            for t in sorted(
                records.tries,
                key=lambda t: (names[t.run_id], t.task_id, t.map_index, t.try_number),
            )
            if t.run_id in names
        ],
    }


def load(path: Path = FIXTURE) -> Any:
    """The fixture as ``dagwick.reliability.Records``."""
    from dagwick.reliability import Graph, Limits, Records, Run, Try

    data = json.loads(path.read_text())

    def graph(g: dict[str, Any]) -> Graph:
        return Graph(
            {t: frozenset(u) for t, u in g["upstream"].items()},
            g["groups"],
            frozenset(g["setup"]),
            frozenset(g["teardown"]),
        )

    def times(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, **{k: _when(row[k]) for k in _TIMES if k in row}}

    return Records(
        runs=[Run(**times(r)) for r in data["runs"]],
        tries=[Try(**times(t)) for t in data["tries"]],
        graph=graph(data["graph"]),
        now=datetime.fromisoformat(data["now"]),
        graphs={v: graph(g) for v, g in data["graphs"].items()},
        graph_version=data["graph_version"],
        limits=Limits(**data["limits"]),
        pools=data["pools"],
        freshness=data["freshness"],
        paused=data["paused"],
    )


def expected(path: Path = FIXTURE) -> dict[str, Any]:
    """The ``/reliability`` response for the fixture, with the default thresholds."""
    from dagwick.settings import DEFAULT_RELIABILITY

    return load(path).summarise(dict(DEFAULT_RELIABILITY))


def _write(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {path}", file=sys.stderr)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("capture", "expect"))
    parser.add_argument("--dag", default=DAG_ID, help="DAG to capture (default: %(default)s)")
    args = parser.parse_args(argv)
    if args.step == "capture":
        from airflow import __version__ as airflow

        from dagwick.reliability import read_reliability

        records = read_reliability(args.dag)
        if records is None:
            raise SystemExit(f"DAG {args.dag} not found: is AIRFLOW_HOME the sandbox's?")
        _write(FIXTURE, dump(records, airflow))
    _write(EXPECTED, expected())


if __name__ == "__main__":
    main()
