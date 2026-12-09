from pathlib import Path


def test_the_sandbox_is_only_reachable_from_this_machine():
    # Everyone who can reach the sandbox is an admin (no login), so it must not listen
    # on the network.
    run = (Path(__file__).parents[1] / "dev" / "run.sh").read_text()
    assert "SIMPLE_AUTH_MANAGER_ALL_ADMINS=True" in run
    assert "export AIRFLOW__API__HOST=127.0.0.1" in run


def test_the_sandbox_creates_the_pool_the_reliability_demo_queues_on():
    root = Path(__file__).parents[1]
    run = (root / "dev" / "run.sh").read_text()
    demo = (root / "dev" / "dags" / "demo_reliability.py").read_text()
    assert 'POOL = "dagwick_demo"' in demo
    assert "airflow pools set dagwick_demo 1 " in run
    assert run.index("airflow pools set") < run.index("exec airflow standalone")


def test_the_reliability_demo_dag_parses(tmp_path):
    from airflow.dag_processing.dagbag import DagBag

    bag = DagBag(str(Path(__file__).parents[1] / "dev" / "dags" / "demo_reliability.py"))
    assert not bag.import_errors
    dag = bag.dags["demo_reliability"]
    pools = {t.task_id: t.pool for t in dag.tasks}
    assert pools["ingest.load_orders"] == pools["ingest.load_customers"] == "dagwick_demo"
    assert dag.max_active_runs == 1
