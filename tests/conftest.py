from __future__ import annotations

import os
import tempfile

os.environ.setdefault("AIRFLOW_HOME", tempfile.mkdtemp(prefix="dagwick-test-"))
os.environ.setdefault("AIRFLOW__CORE__LOAD_EXAMPLES", "False")

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from dagwick.cli import can_load_dags

# Static mode is tested where its users are: with no Airflow installed and on
# Airflow 2 (CI runs the static tests there). Everything else needs Airflow 3.1+,
# so Airflow is only imported when it can load DAGs.
if can_load_dags():
    try:
        from airflow.serialization.serialized_objects import DagSerialization
    except ImportError:
        from airflow.serialization.serialized_objects import SerializedDAG as DagSerialization

needs_airflow = pytest.mark.skipif(
    not can_load_dags(), reason="needs Airflow 3.1+ (static mode is tested without it)"
)

DAGS = Path(__file__).parent.parent / "dev" / "dags"


def _serialized(filename: str):
    try:
        from airflow.dag_processing.dagbag import DagBag
    except ImportError:  # older Airflow 3.x
        from airflow.models.dagbag import DagBag

    bag = DagBag(dag_folder=str(DAGS / filename), safe_mode=False)
    assert not bag.import_errors, bag.import_errors
    (dag,) = bag.dags.values()
    # Score what the api-server sees: the round-tripped serialized DAG.
    return roundtrip(dag)


def roundtrip(dag):
    return DagSerialization.from_dict(DagSerialization.to_dict(dag))


@pytest.fixture(scope="session")
def shining():
    return _serialized("demo_shining_pipeline.py")


@pytest.fixture(scope="session")
def average():
    return _serialized("demo_average_pipeline.py")


@pytest.fixture(scope="session")
def dim():
    return _serialized("dim_dag.py")


def probe(dag_id: str) -> SimpleNamespace:
    """Real runs and tries Airflow 3.4.0 wrote for a probe DAG (golden/reliability_probe.json,
    whose "about" says what each DAG does), as dagwick.reliability records."""
    from dagwick.reliability import Limits, Run, Try

    data = json.loads((Path(__file__).parent / "golden" / "reliability_probe.json").read_text())
    dag = data["dags"][dag_id]

    def when(value):
        return None if value is None else datetime.fromisoformat(value)

    times = ("scheduled", "queued", "start", "end", "first_poke")
    return SimpleNamespace(
        runs=[Run(r["run_id"], r["state"], when(r["start"]), when(r["end"])) for r in dag["runs"]],
        tries=[Try(**{**t, **{k: when(t[k]) for k in times if k in t}}) for t in dag["tries"]],
        limits=Limits(**dag["limits"]),
        paths=dag["paths"],
        pools=data["pools"],
    )


@pytest.fixture
def airflow_db(monkeypatch):
    """A throwaway SQLite database with Airflow's real tables for this Airflow version."""
    from contextlib import contextmanager

    from airflow.models import import_all_models
    from airflow.models.base import Base
    from airflow.utils import session as airflow_session
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    @contextmanager
    def create_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(airflow_session, "create_session", create_session)
    yield engine
    engine.dispose()
