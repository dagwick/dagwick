"""Demo: a DAG whose runs misbehave in every way the Run reliability panel shows (#174).

The other demo DAGs always succeed, so the panel has nothing to say about them. This one
runs every three minutes in the sandbox (``./dev/run.sh``) and, over a few dozen runs,
produces each pattern the panel looks for:

- ``ingest.fetch_api`` is **flaky**: each try fails about 30 % of the time and it has
  three retries, so it almost always recovers. Retry outcomes calls it *Flaky*.
- ``publish`` is **failing**: about one run in eight it fails on every try and uses up
  its one retry. Retry outcomes calls it *Failing* (retries exhausted).
- ``transform_orders`` is **slowing down** on the critical path: after STEP_AFTER runs
  it takes STEP_SECONDS longer. Duration drift puts the slowdown on it.
- ``build_report`` is the **longest task but off the critical path**: it runs beside
  the main chain and finishes with time to spare. Critical path says optimising it
  saves 0 s.
- ``ingest.load_orders`` and ``ingest.load_customers`` share the one-slot pool POOL
  (``dev/run.sh`` creates it), so one always **waits in the queue** for the other.
- ``score_partition`` is a **mapped task** (x5) and ``ingest`` a **task group**.

Set ``DAGWICK_DEMO_SEED`` (any text) to make the failures reproducible, for example for
screenshots: each try's luck then depends only on the seed, the run's number and the
try, not on chance. Without it the failures are random.
"""

from __future__ import annotations

import hashlib
import os
import random
import time
from datetime import timedelta

import pendulum
from airflow.sdk import DAG, get_current_context, task, task_group

DAG_ID = "demo_reliability"
POOL = "dagwick_demo"  # one slot, created by dev/run.sh
FLAKY_FAIL_RATE = 0.3  # per try of ingest.fetch_api
FAILING_RUN_RATE = 1 / 8  # runs in which publish fails on every try
STEP_AFTER = 20  # runs before transform_orders slows down
STEP_SECONDS = 10.0  # how much slower it gets


def _run_number() -> int:
    """This run's number: the runs of this DAG that finished before it, plus one. With
    ``max_active_runs=1`` runs never overlap, so it stays the same during a run (runs
    still queued don't count)."""
    ti = get_current_context()["ti"]
    return ti.get_dr_count(dag_id=DAG_ID, states=["success", "failed"]) + 1


def _luck(*key: object) -> float:
    """A number in [0, 1): from the seed and ``key`` when DAGWICK_DEMO_SEED is set
    (reproducible), else random."""
    seed = os.environ.get("DAGWICK_DEMO_SEED")
    if seed is None:
        return random.random()
    digest = hashlib.sha256(":".join(map(str, (seed, *key))).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _work(seconds: float) -> None:
    time.sleep(seconds)


with DAG(
    dag_id=DAG_ID,
    schedule="*/3 * * * *",
    start_date=pendulum.datetime(2025, 1, 1, tz="UTC"),
    catchup=False,
    max_active_runs=1,
    tags=["demo", "reliability"],
    description="Misbehaves on purpose: flaky, failing, slowing and queued tasks.",
    doc_md=__doc__,
    default_args={
        "owner": "data-team",
        "retries": 1,
        "retry_delay": timedelta(seconds=5),
        "execution_timeout": timedelta(minutes=5),
    },
    dagrun_timeout=timedelta(minutes=15),
):

    @task
    def start() -> None:
        """Nothing to do: the run's first task, so every branch starts together."""

    @task_group
    def ingest() -> None:
        @task(retries=3, retry_delay=timedelta(seconds=5))
        def fetch_api() -> None:
            """Flaky: fails about 30 % of tries, so it nearly always recovers on a retry."""
            _work(3)
            ti = get_current_context()["ti"]
            if _luck(_run_number(), "fetch_api", ti.try_number) < FLAKY_FAIL_RATE:
                raise RuntimeError("upstream API timed out (demo: flaky)")

        # Both loads need the one slot of POOL, so one of them queues for the other.
        @task(pool=POOL)
        def load_orders() -> None:
            _work(6)

        @task(pool=POOL)
        def load_customers() -> None:
            _work(6)

        fetch_api() >> [load_orders(), load_customers()]

    @task
    def transform_orders() -> None:
        """On the critical path, and STEP_SECONDS slower after STEP_AFTER runs."""
        _work(8 + (STEP_SECONDS if _run_number() > STEP_AFTER else 0))

    @task
    def score_partition(part: int) -> None:
        """Mapped over five partitions."""
        _work(1 + part % 2)

    @task
    def build_report() -> None:
        """The longest single task, but beside the main chain with time to spare: off
        the critical path."""
        _work(20)

    @task
    def publish() -> None:
        """Failing: about one run in eight it fails on every try, using up its retry."""
        _work(1)
        if _luck(_run_number(), "publish") < FAILING_RUN_RATE:
            raise RuntimeError("target table is locked (demo: failing)")

    first = start()
    last = publish()
    first >> ingest() >> transform_orders() >> score_partition.expand(part=list(range(5))) >> last
    first >> build_report() >> last
