"""Baselines: adopt Dagwick in a repository that already has problems.

``dagwick check --write-baseline dagwick-baseline.json`` records the problems
found today. ``dagwick check --baseline dagwick-baseline.json`` then reports, and
fails on, only the problems that are not in that file.

A problem is matched by its DAG, its check and what it is about: a task, an
import, a kind of secret, or nothing for the DAG as a whole (the ``subject`` of a
:class:`~dagwick.lint.Diagnostic`). Never by line number, so editing a DAG file
doesn't break the baseline. The same problem twice is counted twice, and a problem
known for the whole DAG covers that check's problems with single tasks (see
:func:`compare`).

The file is JSON with one problem per line, sorted, so it diffs cleanly in review::

    {
      "version": 1,
      "mode": "full",
      "problems": [
        {"dag_id": "sales", "check": "dagrun_timeout", "file": "dags/sales.py"},
        {"dag_id": "sales", "check": "retries", "item": "load", "file": "dags/sales.py"}
      ]
    }

``file`` (relative to the baseline) is not part of the match. It tells which
problems a run looked at: a run on a few files (pre-commit) leaves the other DAGs'
problems alone, and a run on the whole folder notices DAGs that were deleted.

``mode`` is how the problems were found: ``full`` (the DAGs were loaded by Airflow)
or ``static`` (``dagwick check --static`` read the source). A static run skips the
checks the source can't answer, so comparing it with a full baseline would report
every one of their problems as fixed. Runs and baselines of different modes are
refused (see :func:`mismatch`). A baseline without ``mode`` predates static mode,
so it is ``full``.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any

from dagwick.lint import Diagnostic

FORMAT = 1  # the file's layout; a baseline from a newer layout is refused, not misread
FULL = "full"  # the DAGs were loaded by Airflow
STATIC = "static"  # dagwick check --static read the DAG files' source
MODES = (FULL, STATIC)


class BaselineError(Exception):
    """A baseline file that can't be read, or isn't a Dagwick baseline."""


@dataclass(frozen=True, order=True)
class Entry:
    """One problem as a baseline knows it."""

    dag_id: str
    check: str
    item: str = ""  # what it is about: a task_id, an import, ...; "" for the whole DAG

    @classmethod
    def of(cls, d: Diagnostic) -> Entry:
        return cls(d.dag_id, d.check_id, d.subject)

    def __str__(self) -> str:
        return ": ".join(part for part in (self.dag_id, self.check, self.item) if part)


def _absolute(path: str | os.PathLike[str]) -> Path:
    """An absolute, normalized path. Symlinks are kept: the user's paths read as typed."""
    return Path(os.path.abspath(path))


@dataclass
class Baseline:
    """How many times each problem is known, and the file each DAG is in."""

    counts: Counter[Entry] = field(default_factory=Counter)
    files: dict[str, Path] = field(default_factory=dict)  # dag_id -> absolute path
    mode: str = FULL  # how the problems were found: FULL or STATIC

    @classmethod
    def of(cls, found: Iterable[Diagnostic], mode: str = FULL) -> Baseline:
        baseline = cls(mode=mode)
        for d in found:
            baseline.counts[Entry.of(d)] += 1
            baseline.files.setdefault(d.dag_id, _absolute(d.path))
        return baseline

    @property
    def total(self) -> int:
        return self.counts.total()

    @property
    def dags(self) -> int:
        return len({entry.dag_id for entry in self.counts})


@dataclass(frozen=True)
class Scope:
    """What one run of ``dagwick check`` looked at."""

    dag_ids: frozenset[str]
    paths: tuple[Path, ...]  # the files and folders given on the command line
    failed: frozenset[Path]  # files that failed to load, so their DAGs are unknown

    @classmethod
    def of(
        cls,
        reports: Iterable[Mapping[str, Any]],
        paths: Iterable[str | os.PathLike[str]],
        errors: Iterable[str],
    ) -> Scope:
        return cls(
            frozenset(r["dag_id"] for r in reports),
            tuple(_absolute(p) for p in paths),
            frozenset(_absolute(f) for f in errors),
        )

    def covers(self, dag_id: str, file: Path | None) -> bool:
        """Whether this run would have found the DAG's problems, if it still had them.

        Yes for a DAG it checked. For any other DAG, yes when the run looked at its
        file and the file loaded: the DAG was deleted or renamed. A DAG whose file is
        unknown, wasn't looked at, or failed to load is left alone.
        """
        if dag_id in self.dag_ids:
            return True
        if file is None or file in self.failed:
            return False
        return any(file == p or p in file.parents for p in self.paths)


@dataclass(frozen=True)
class Comparison:
    """What ``dagwick check --baseline`` reports."""

    new: list[Diagnostic]  # problems the baseline doesn't know
    known: int  # problems it knows
    fixed: Counter[Entry]  # problems it knows that the run looked for and didn't find


def compare(found: Sequence[Diagnostic], baseline: Baseline, scope: Scope) -> Comparison:
    """Split ``found`` into new and known problems, and list what was fixed.

    When a problem is in the baseline fewer times than it is found, the ones found
    last (by place in the file) are new.

    A check about every task names no task when none of them passes ("no task
    retries"), and names the others once one does. So a problem the baseline knows
    for the whole DAG covers that check's problems with single tasks: fixing some
    tasks is never a new problem. The other way round, the baseline's problems with
    single tasks are not fixed while the whole DAG has the problem.
    """
    left = baseline.counts.copy()
    whole = {(e.dag_id, e.check) for e in baseline.counts if not e.item}
    new = []
    for d in found:
        entry = Entry.of(d)
        if left[entry] > 0:
            left[entry] -= 1
        elif not (entry.item and (entry.dag_id, entry.check) in whole):
            new.append(d)
    found_whole = {(d.dag_id, d.check_id) for d in found if not d.subject}
    found_parts = {(d.dag_id, d.check_id) for d in found if d.subject}
    fixed: Counter[Entry] = Counter()
    for entry, n in left.items():
        group = (entry.dag_id, entry.check)
        if n < 1 or group in (found_whole if entry.item else found_parts):
            continue  # still found, as a problem with the whole DAG or with its tasks
        if scope.covers(entry.dag_id, baseline.files.get(entry.dag_id)):
            fixed[entry] = n
    return Comparison(new, len(found) - len(new), fixed)


def update(previous: Baseline | None, found: Baseline, scope: Scope) -> Baseline:
    """The problems ``found``, plus those ``previous`` knows about DAGs the run didn't cover."""
    merged = Baseline(found.counts.copy(), dict(found.files), found.mode)
    if previous is None:
        return merged
    for entry, n in previous.counts.items():
        file = previous.files.get(entry.dag_id)
        if not scope.covers(entry.dag_id, file):
            merged.counts[entry] += n
            if file is not None:
                merged.files.setdefault(entry.dag_id, file)
    return merged


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _entries(rows: list[Any], folder: Path, name: str, mode: str) -> Baseline:
    baseline = Baseline(mode=mode)
    for n, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise BaselineError(f"{name}: problem {n} is not a JSON object.")
        dag_id, check, item = row.get("dag_id"), row.get("check"), row.get("item", "")
        count, file = row.get("count", 1), row.get("file")
        if not (isinstance(dag_id, str) and dag_id and isinstance(check, str) and check):
            raise BaselineError(f'{name}: problem {n} needs a "dag_id" and a "check".')
        if not isinstance(item, str):
            raise BaselineError(f'{name}: problem {n} has an "item" that is not text.')
        if not _is_count(count):
            raise BaselineError(f'{name}: problem {n} has a "count" that is not 1 or more.')
        if file is not None and not (isinstance(file, str) and file):
            raise BaselineError(f'{name}: problem {n} has a "file" that is not a path.')
        baseline.counts[Entry(dag_id, check, item)] += count
        if file:
            try:
                path = _absolute(os.path.join(folder, file))
            except (ValueError, OSError):  # Windows refuses some paths, e.g. with a NUL
                raise BaselineError(
                    f'{name}: problem {n} has a "file" that is not a path.'
                ) from None
            baseline.files.setdefault(dag_id, path)
    return baseline


def loads(text: str, folder: str | os.PathLike[str], name: str = "the baseline") -> Baseline:
    """Read a baseline; a relative ``file`` is relative to ``folder``.

    Raises :class:`BaselineError`, naming the file as ``name``, for anything that
    isn't a baseline Dagwick can read.
    """
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:  # ValueError: also a number too long to read
        raise BaselineError(f"{name} is not valid JSON: {exc}.") from None
    if not isinstance(data, dict) or not isinstance(data.get("problems"), list):
        raise BaselineError(f'{name} is not a Dagwick baseline: it has no "problems" list.')
    version = data.get("version")
    if not (_is_count(version) and version == FORMAT):
        if _is_count(version) and version > FORMAT:
            raise BaselineError(f"{name} was written by a newer Dagwick. Upgrade to read it.")
        raise BaselineError(f'{name} is not a Dagwick baseline: its "version" is not {FORMAT}.')
    mode = data.get("mode", FULL)
    if mode not in MODES:
        raise BaselineError(f'{name} has a "mode" that is not "{FULL}" or "{STATIC}".')
    return _entries(data["problems"], _absolute(folder), name, mode)


def _relative(file: Path, folder: Path) -> str:
    try:
        return PurePath(os.path.relpath(file, folder)).as_posix()
    except ValueError:  # on another drive (Windows)
        return file.as_posix()


def _json_line(row: dict[str, Any]) -> str:
    line = json.dumps(row, ensure_ascii=False)
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate can't be written as UTF-8: escape it
        line = json.dumps(row)
    return line


def dumps(baseline: Baseline, folder: str | os.PathLike[str]) -> str:
    """The baseline as JSON, one problem per line, sorted; files relative to ``folder``."""
    base = _absolute(folder)
    rows = []
    for entry in sorted(baseline.counts):
        count = baseline.counts[entry]
        if count < 1:
            continue
        row: dict[str, Any] = {"dag_id": entry.dag_id, "check": entry.check}
        if entry.item:
            row["item"] = entry.item
        if count > 1:
            row["count"] = count
        file = baseline.files.get(entry.dag_id)
        if file is not None:
            row["file"] = _relative(file, base)
        rows.append("    " + _json_line(row))
    problems = "[\n" + ",\n".join(rows) + "\n  ]" if rows else "[]"
    mode = json.dumps(baseline.mode)
    return f'{{\n  "version": {FORMAT},\n  "mode": {mode},\n  "problems": {problems}\n}}\n'


def _run_of(mode: str) -> str:
    return "a static run (--static)" if mode == STATIC else "a full run (without --static)"


def mismatch(baseline: Baseline, mode: str, name: str) -> str | None:
    """Why a run in ``mode`` can't use ``baseline``, or None when the modes match.

    A static run skips the checks the source can't answer: against a full baseline
    their problems would all look fixed, and the other way round all look new.
    """
    if baseline.mode == mode:
        return None
    return (
        f"{name} was written by {_run_of(baseline.mode)}, but this is {_run_of(mode)}. "
        "Static and full runs check different things, so they can't share a baseline: "
        f"run {'with' if baseline.mode == STATIC else 'without'} --static, or write a "
        "separate baseline for this mode."
    )


def read(path: Path) -> Baseline:
    """Read the baseline file at ``path``."""
    try:
        text = path.read_text(encoding="utf-8-sig")  # -sig: an editor may have added a BOM
    except FileNotFoundError:
        raise BaselineError(f"{path} doesn't exist. Write it with --write-baseline.") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise BaselineError(f"can't read {path}: {exc}") from None
    return loads(text, _absolute(path).parent, str(path))


def write(path: Path, baseline: Baseline) -> None:
    """Write ``baseline`` to ``path``, with LF line endings on every system."""
    path.write_text(dumps(baseline, _absolute(path).parent), encoding="utf-8", newline="\n")
