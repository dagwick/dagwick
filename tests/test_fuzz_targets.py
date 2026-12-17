"""The fuzz targets in fuzz/ run in CI on a few fixed inputs.

Atheris only runs on Linux (see .clusterfuzzlite/), so this keeps the targets
importable and correct everywhere, and turns past crashes into regression tests.
"""

from __future__ import annotations

import importlib.util
import random
from pathlib import Path

import pytest

FUZZ = Path(__file__).parent.parent / "fuzz"
DAGS = Path(__file__).parent.parent / "dev" / "dags"


def _target(name: str):
    spec = importlib.util.spec_from_file_location(name, FUZZ / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.TestOneInput


def _inputs() -> list[bytes]:
    rng = random.Random(1234)
    fixed = [
        b"",
        b"\x00",
        b"\xff\xfe",
        b"auto",
        b"off, newroz,eid,unknown",
        b"A:95, B:80, C:61, D:41",
        b"A:10, B:20",
        b"A:nan, B:inf, C:-1, D:1e400",
        b"retries:20, tags:0, x:-3, y:1.5, :, a:, :b,,",
        b"# dagwick: ack catchup, retries -- backfills\n# dagwick: ack x\n",
        b"# dagwick: ack retries -- a, until 2027-02-30\n"
        b"# dagwick: ack retries -- b until 9999-99-99\n",
        b"# dagwick: ack catchup -- until 0000-01-01\n"
        b"# dagwick: ack catchup -- x, until 2000-01-01\n",
        b"# dagwick: ack retries -- until\xef\xbf\xbd 1\n# dagwick: ack retries -- , until 1-\n",
        b"from airflow.models import Variable\nx = Variable.get('k')\npassword = 'hunter22'\n",
        b"from airflow.operators.bash import BashOperator\n",
        b"from airflow.operators.python import (\n"
        b"    PythonOperator,\n    get_current_context as g,\n)\n",
        b"default_args = {\r\n    r'owner': 'x'  # c\r\n}\r\nDAG('d', default_args={})\n",
        b"if 1: from airflow.operators.bash import BashOperator; x = 1\n",
        b"S = S + d\nA = B\nB = A\ndefault_args = {**default_args, 'start_date': A}\n"
        b"default_args['start_date'] = now()\nDAG('d', start_date=S, default_args=dict(x | y))\n",
        b"(" * 300 + b")" * 300,
        b"def f(:\n\t\x0c'''",
        b'{"version": 1, "problems": [{"dag_id": "d", "check": "c", "item": "\\ud800 \xc3\xbc",'
        b' "count": 3, "file": "//x/../y.py"}, {"dag_id": "d", "check": "c", "file": "z"},'
        b' {"dag_id": "e", "check": "c", "file": "a\\u0000b"}, {"dag_id": "f", "check": "c",'
        b' "file": "."}]}',
        b'{"version": 1, "problems": [' + b"[" * 5000 + b"]}",
        b'{"version": 1, "problems": [{"dag_id": "d", "check": "c", "count": 1' + b"0" * 5000,
        b'{"version": 2, "problems": []}',
    ]
    fixed += [path.read_bytes() for path in sorted(DAGS.glob("*.py"))]
    fixed += [rng.randbytes(rng.randint(1, 200)) for _ in range(50)]
    return fixed


@pytest.mark.parametrize(
    "name", ["fuzz_settings", "fuzz_dag_source", "fuzz_fix", "fuzz_baseline", "fuzz_reliability"]
)
def test_fuzz_target_accepts_inputs(name):
    target = _target(name)
    for data in _inputs():
        target(data)
