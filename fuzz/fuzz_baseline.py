"""Fuzz target: reading a baseline file (`dagwick check --baseline`).

The baseline is a file in the repository, so a pull request can change it. Any
content must give a BaselineError, or a baseline that is written back as UTF-8
and read again to the same problems. No other exception may escape.

Run with Atheris (Linux), or through ClusterFuzzLite (.clusterfuzzlite/):

    python fuzz/fuzz_baseline.py -atheris_runs=100000
"""

from __future__ import annotations

import sys

from dagwick.baseline import BaselineError, dumps, loads

FOLDER = "/repo"


def TestOneInput(data: bytes) -> None:
    try:
        known = loads(data.decode("utf-8", errors="replace"), FOLDER)
    except BaselineError:
        return
    written = dumps(known, FOLDER)
    again = loads(written.encode("utf-8").decode("utf-8"), FOLDER)
    assert again.counts == known.counts, (known, again)
    assert dumps(again, FOLDER) == written  # writing it again changes nothing


def main() -> None:
    import atheris

    atheris.instrument_all()
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
