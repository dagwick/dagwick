from __future__ import annotations

import os
import tempfile

os.environ.setdefault("AIRFLOW_HOME", tempfile.mkdtemp(prefix="dagwick-test-"))
os.environ.setdefault("AIRFLOW__CORE__LOAD_EXAMPLES", "False")

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

try:  # noqa: E402
    from airflow.serialization.serialized_objects import DagSerialization
except ImportError:
    from airflow.serialization.serialized_objects import SerializedDAG as DagSerialization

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
    return engine
