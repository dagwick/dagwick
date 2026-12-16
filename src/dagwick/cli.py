from __future__ import annotations

import argparse
import contextlib
import difflib
import importlib.util
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from dagwick import __version__
from dagwick.core import Context, score_dag

if TYPE_CHECKING:
    from dagwick import output
    from dagwick.baseline import Baseline, Comparison, Entry
    from dagwick.lint import Diagnostic

GRADES = ("A", "B", "C", "D", "F")
FORMATS = ("text", "json", "github", "sarif")
ICON = {"fail": "x", "warn": "!"}

OK, BELOW_GRADE, LOAD_ERROR = 0, 1, 2
NEW_PROBLEMS = 1  # with --baseline: a problem that isn't in the baseline
USAGE_ERROR = 2  # same code argparse uses for a bad command line

DISPUTE_URL = "https://github.com/dagwick/dagwick/issues/new?template=dispute.yml"
DISPUTE_HINT = f"Disagree with a check or hit a false positive? Tell us: {DISPUTE_URL}"

NEEDS_AIRFLOW = (
    "Dagwick needs Airflow 3.1+ to load DAGs. "
    "Run 'dagwick check --static' to check the source only."
)
MIN_AIRFLOW = (3, 1)


def airflow_version() -> tuple[int, int] | None:
    """The installed Airflow's (major, minor); None when Airflow can't be imported.

    An unreadable version string counts as new enough: loading the DAGs then says
    what is wrong.
    """
    try:
        import airflow
    except ImportError:
        return None
    m = re.match(r"(\d+)\.(\d+)", str(getattr(airflow, "__version__", "")))
    return (int(m[1]), int(m[2])) if m else MIN_AIRFLOW


def can_load_dags() -> bool:
    """Whether full mode can run: Airflow 3.1+ is installed."""
    version = airflow_version()
    return version is not None and version >= MIN_AIRFLOW


def _dagbag(path: Path) -> Any:
    try:
        from airflow.dag_processing.dagbag import DagBag
    except ImportError:
        from airflow.models.dagbag import DagBag
    try:
        return DagBag(dag_folder=str(path), include_examples=False)
    except TypeError:
        return DagBag(dag_folder=str(path))


def _serialization() -> Any:
    try:
        from airflow.serialization.serialized_objects import DagSerialization
    except ImportError:
        from airflow.serialization.serialized_objects import SerializedDAG as DagSerialization
    return DagSerialization


def _stat_path(root: Path, stat_file: str) -> str:
    if root.is_file():
        return str(root.resolve())
    file = Path(stat_file)
    return str((file if file.is_absolute() else root / file).resolve())


def load(paths: Sequence[Path]) -> tuple[list[tuple[Any, dict[str, Any]]], dict[str, str]]:
    from dagwick.checks._sensors import sensor_task_ids

    serialization = _serialization()
    found: list[tuple[Any, str, float | None]] = []
    errors: dict[str, str] = {}
    for path in paths:
        # DagBag gets an absolute path: given a relative folder, Airflow 3.4 joins it to
        # an import error's path twice (dags/dags/x.py). Paths are shown as they were given.
        folder = Path(os.path.abspath(path))
        shown = os.path.relpath if not path.is_absolute() else str
        bag = _dagbag(folder)
        errors.update({shown(file): error for file, error in bag.import_errors.items()})
        seconds = {
            _stat_path(folder, stat.file): stat.duration.total_seconds()
            for stat in bag.dagbag_stats
        }
        for dag in bag.dags.values():
            fileloc = shown(str(dag.fileloc))
            found.append((dag, fileloc, seconds.get(str(Path(fileloc).resolve()))))
    per_file = Counter(fileloc for _, fileloc, _ in found)
    sources: dict[str, str | None] = {}
    scored = []
    for dag, fileloc, parse in found:
        if fileloc not in sources:
            try:
                sources[fileloc] = Path(fileloc).read_text(encoding="utf-8")
            except OSError:
                sources[fileloc] = None
        data = serialization.to_dict(dag)
        context = Context(
            dags_in_file=per_file[fileloc],
            source=sources[fileloc],
            parse_seconds=parse,
            sensor_tasks=sensor_task_ids(data),
        )
        report = score_dag(serialization.from_dict(data), context)
        scored.append((dag, {**report, "file": fileloc}))
    return scored, errors


def with_mode(reports: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    """The reports with how they were made: ``mode`` and how many checks ran.

    ``mode`` is ``full`` (loaded by Airflow) or ``static`` (``--static``). A check ran
    when it isn't SKIP: the grade is over those, ``checks_total`` counts them all.
    """
    return [
        {
            **r,
            "mode": mode,
            "checks_run": sum(c["status"] != "skip" for c in r["checks"]),
            "checks_total": len(r["checks"]),
        }
        for r in reports
    ]


def below(grade: str, minimum: str | None) -> bool:
    return minimum is not None and GRADES.index(grade) > GRADES.index(minimum)


def render(
    reports: list[dict[str, Any]],
    errors: dict[str, str],
    minimum: str | None,
    out: TextIO,
    *,
    shown: list[dict[str, Any]] | None = None,
    new: int | None = None,
    known: int = 0,
    no_dags: Sequence[str] = (),
    static: bool = False,
) -> None:
    """Print each DAG's grade and problems, then a summary of all ``reports``.

    With ``--baseline``, ``shown`` holds the reports cut down to their new problems
    (see :func:`only_new`), ``new`` counts them and ``known`` counts the problems
    already in the baseline. ``no_dags`` lists the files in which ``--static`` found
    no DAG (a factory that builds its dag_ids when the file is parsed). With
    ``static``, each grade says how many checks ran and the summary says static mode.
    """
    for file, error in sorted(errors.items()):
        last = error.strip().splitlines()[-1] if error.strip() else "import error"
        print(f"ERROR  {file}\n       {last}", file=out)
    for file in sorted(no_dags):
        print(f"-      {file}\n       {NO_DAG_FOUND}", file=out)
    for r in sorted(reports if shown is None else shown, key=lambda r: (r["score"], r["dag_id"])):
        flag = "  <- below " + minimum if below(r["grade"], minimum) else ""
        ran = f"  static, {r['checks_run']} of {r['checks_total']} checks" if static else ""
        line = f"{r['grade']}  {r['score']:5.1f}  {r['dag_id']}  ({r['file']}){ran}{flag}"
        print(line, file=out)
        for c in r["checks"]:
            if c["status"] in ICON:
                hint = fixable_hint(c["id"])
                if c.get("ack_expired"):
                    hint += f" (ack expired on {c['ack_expired']})"
                print(f"       {ICON[c['status']]} {c['title']}: {c['fix']}{hint}", file=out)
                for item in c["items"][:5]:
                    print(f"           {item}", file=out)
            elif c["status"] == "ack" and c.get("ack_note"):
                print(f"       ~ {c['title']}: {c['ack_note']}", file=out)
    failing = sum(below(r["grade"], minimum) for r in reports)
    summary = f"{len(reports)} DAG{'s' if len(reports) != 1 else ''} checked"
    if new is not None:
        summary += f", {_plural(new, 'new problem')}, {known} already in the baseline"
    if minimum:
        summary += f", {failing} below grade {minimum}"
    expired = sum(r.get("expired_acks", 0) for r in reports)
    if expired:
        summary += f", {expired} expired ack{'s' if expired != 1 else ''}"
    if errors:
        summary += f", {len(errors)} file{'s' if len(errors) != 1 else ''} failed to load"
    if no_dags:
        summary += f", no DAG found statically in {_plural(len(no_dags), 'file')}"
    if static:
        summary += " (static mode)"
    print(summary, file=out)


def render_acks(
    found: list[output.AckEntry],
    reports: list[dict[str, Any]],
    errors: dict[str, str],
    minimum: str | None,
    out: TextIO,
    *,
    static: bool = False,
) -> None:
    """``--only-acks``: each DAG's acknowledged checks and expired acks, then a summary.

    A DAG without one is left out, unless it is below ``minimum``, so the output still
    says why the command failed. With ``static``, the summary says static mode.
    """
    for file, error in sorted(errors.items()):
        last = error.strip().splitlines()[-1] if error.strip() else "import error"
        print(f"ERROR  {file}\n       {last}", file=out)
    by_dag: dict[str, list[output.AckEntry]] = {}
    for a in found:
        by_dag.setdefault(a.dag_id, []).append(a)
    for r in sorted(reports, key=lambda r: (r["score"], r["dag_id"])):
        acks = by_dag.get(r["dag_id"], [])
        if not acks and not below(r["grade"], minimum):
            continue
        flag = "  <- below " + minimum if below(r["grade"], minimum) else ""
        print(f"{r['grade']}  {r['score']:5.1f}  {r['dag_id']}  ({r['file']}){flag}", file=out)
        for a in acks:
            icon = ICON.get(a.check["status"], "!") if a.expired else "~"
            where = f" (line {a.line})" if a.line else ""
            print(f"       {icon} {a.check['title']}: {a.summary}{where}", file=out)
    acked = sum(not a.expired for a in found)
    expired = len(found) - acked
    summary = f"{_plural(len(reports), 'DAG')} checked, {_plural(acked, 'acknowledged check')}"
    summary += f", {_plural(expired, 'expired ack')}"
    if minimum:
        summary += f", {sum(below(r['grade'], minimum) for r in reports)} below grade {minimum}"
    if errors:
        summary += f", {len(errors)} file{'s' if len(errors) != 1 else ''} failed to load"
    if static:
        summary += " (static mode)"
    print(summary, file=out)


def ack_json(found: list[output.AckEntry], reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``--only-acks --format json``: the DAGs with an ack, each with only those checks.

    The score and counts are the DAG's own; each check has ``ack_line``, the line of
    its ``# dagwick: ack`` comment (null when it can't be found).
    """
    lines = {(a.dag_id, a.check["id"]): a.line for a in found}
    dags = []
    for r in reports:
        checks = [
            {**c, "ack_line": lines[r["dag_id"], c["id"]]}
            for c in r["checks"]
            if (r["dag_id"], c["id"]) in lines
        ]
        if checks:
            dags.append({**r, "checks": checks})
    return dags


NO_DAG_FOUND = (
    "no DAG found statically: its dag_ids aren't written in the file "
    "(a DAG factory?), so --static can't check it"
)


def fixable_hint(check_id: str) -> str:
    """Tell the reader when `dagwick fix` can fix a check."""
    from dagwick.fix import FIXERS

    fixer = FIXERS.get(check_id)
    if fixer is None:
        return ""
    return " [dagwick fix]" if fixer.safe else " [dagwick fix --unsafe-fixes]"


# Folders that hold installed or generated code, never DAGs: `dagwick fix --write .`
# must not rewrite a virtualenv's packages (Airflow's own example DAGs among them).
SKIPPED_FOLDERS = frozenset(
    {
        "__pycache__",
        "site-packages",
        "dist-packages",
        "node_modules",
        "venv",
        "env",
        "build",
        "dist",
    }
)


def _skipped_folder(folder: Path) -> bool:
    return (
        folder.name.startswith(".")
        or folder.name in SKIPPED_FOLDERS
        or (folder / "pyvenv.cfg").exists()  # a virtualenv, whatever it is called
    )


def python_files(paths: Sequence[Path]) -> list[Path]:
    """The .py files in ``paths``.

    Inside a folder it skips hidden folders, ``__pycache__``, virtualenvs and package
    or build folders (``SKIPPED_FOLDERS``). A path given on the command line is used
    as it is.
    """
    found: list[Path] = []
    for path in paths:
        if path.is_file():
            found.append(path)
            continue
        for root, folders, files in os.walk(path):
            here = Path(root)
            folders[:] = sorted(f for f in folders if not _skipped_folder(here / f))
            found.extend(here / f for f in sorted(files) if f.endswith(".py"))
    return found


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _fix(paths: Sequence[Path], write: bool, unsafe: bool, out: TextIO, err: TextIO) -> int:
    from dagwick.fix import fix_source

    if importlib.util.find_spec("airflow") is None:
        print(
            "dagwick: Airflow is not installed here, so deprecated imports can't be fixed "
            "(Dagwick reads the new paths from Airflow itself).",
            file=err,
        )
    fixed = files = skipped = 0
    failed = False
    for path in python_files(paths):
        try:
            with path.open(encoding="utf-8", newline="") as f:
                text = f.read()
            result = fix_source(text, unsafe=unsafe)
        except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
            print(f"dagwick: can't fix {path}: {type(exc).__name__}: {exc}", file=err)
            failed = True
            continue
        for f in result.applied:
            print(f"{path}:{f.line}: {f.check_id}: {f.message}", file=out)
        for f in result.unsafe_skipped:
            print(f"{path}:{f.line}: {f.check_id}: {f.message} [--unsafe-fixes]", file=out)
        skipped += len(result.unsafe_skipped)
        if not result.applied:
            continue
        fixed += len(result.applied)
        files += 1
        if write:
            with path.open("w", encoding="utf-8", newline="") as f:
                f.write(result.text)
        else:
            diff = difflib.unified_diff(
                text.splitlines(keepends=True),
                result.text.splitlines(keepends=True),
                f"a/{path}",
                f"b/{path}",
            )
            out.writelines(diff)
    problems = _plural(fixed, "problem")
    if write:
        print(f"Fixed {problems} in {_plural(files, 'file')}.", file=out)
    elif fixed:
        print(
            f"Would fix {problems} in {_plural(files, 'file')}. "
            "Run with --write to apply the changes.",
            file=out,
        )
    else:
        print("Nothing to fix.", file=out)
    if skipped:
        more = "1 more fix" if skipped == 1 else f"{skipped} more fixes"
        print(
            f"{more} with --unsafe-fixes. They change what the DAG does, so review each one.",
            file=out,
        )
    if failed:
        return LOAD_ERROR
    return BELOW_GRADE if fixed and not write else OK


def problems(reports: list[dict[str, Any]]) -> list[output.Problem]:
    """Every problem in ``reports``, each with its place in the file, minus ``# noqa``."""
    from dagwick import output
    from dagwick.fix import FIXERS

    fixable = {check_id: "safe" if f.safe else "unsafe" for check_id, f in FIXERS.items()}
    return output.problems(reports, output.locators(reports), fixable)


def write_machine_output(
    fmt: str,
    reports: list[dict[str, Any]],
    errors: dict[str, str],
    root: Path,
    out: TextIO,
    found: list[output.Problem] | None = None,
    *,
    static: bool = False,
) -> None:
    """Write ``github`` annotations or a ``sarif`` log; paths are relative to ``root``.

    ``found`` is the problems to write (all of them when None). ``static`` marks the
    output as coming from ``--static``.
    """
    from dagwick import output
    from dagwick.core import registered_checks

    if found is None:
        found = problems(reports)
    if fmt == "github":
        out.write(output.github(found, errors, root, static=static))
        return
    specs = {s.id: s for s in registered_checks()}
    json.dump(output.sarif(reports, found, errors, root, specs, static=static), out, indent=2)
    out.write("\n")


def flagged(reports: list[dict[str, Any]]) -> bool:
    """Whether any built-in check failed or warned, so a dispute could make sense."""
    return any(
        c["status"] in ICON and c.get("pack", "dagwick") == "dagwick"
        for r in reports
        for c in r["checks"]
    )


# --baseline and --write-baseline ----------------------------------------------------


def only_new(
    reports: list[dict[str, Any]], new: Sequence[Diagnostic], minimum: str | None
) -> list[dict[str, Any]]:
    """The reports cut down to the problems in ``new``, for the text output.

    A check keeps only its new items. A DAG with no new problem is left out, unless
    it is below ``minimum``, so the output still says why the command failed.
    """
    items: dict[tuple[str, str], set[str]] = {}
    for d in new:
        items.setdefault((d.dag_id, d.check_id), set()).add(d.item)
    shown = []
    for r in reports:
        checks = []
        for c in r["checks"]:
            found = items.get((r["dag_id"], c["id"]))
            if found is None:
                continue
            kept = [item for item in c["items"] if item in found]
            checks.append({**c, "items": kept} if kept else c)  # none kept: about the DAG
        if checks or below(r["grade"], minimum):
            shown.append({**r, "checks": checks})
    return shown


def fixed_lines(fixed: Counter[Entry], path: Path) -> list[str]:
    """Say which problems in the baseline are fixed, so the baseline only shrinks."""
    if not fixed:
        return []
    n = fixed.total()
    lines = [f"{_plural(n, 'fixed problem')} can be removed from the baseline ({path}):"]
    for entry in sorted(fixed):
        times = f" ({fixed[entry]} times)" if fixed[entry] > 1 else ""
        lines.append(f"       {entry}{times}")
    lines.append("To update it, run the same command with --write-baseline instead of --baseline.")
    return lines


def baseline_json(compared: Comparison, path: Path) -> dict[str, Any]:
    """The ``baseline`` key of ``--format json`` output."""
    return {
        "path": str(path),
        "new": [
            {
                "dag_id": d.dag_id,
                "check": d.check_id,
                "item": d.subject,
                "file": d.path,
                "line": d.line,
                "col": d.col,
            }
            for d in compared.new
        ],
        "known": compared.known,
        "fixed": [
            {"dag_id": e.dag_id, "check": e.check, "item": e.item, "count": n}
            for e, n in sorted(compared.fixed.items())
        ],
    }


def _previous_baseline(path: Path) -> Baseline | None:
    """The baseline ``--write-baseline`` updates, or None when there is none yet."""
    from dagwick import baseline

    if path.is_dir():
        raise baseline.BaselineError(f"can't write {path}: it is a folder.")
    if not path.parent.is_dir():
        raise baseline.BaselineError(f"can't write {path}: there is no folder {path.parent}.")
    if not path.exists():
        return None
    try:
        return baseline.read(path)
    except baseline.BaselineError as exc:
        raise baseline.BaselineError(f"{exc} Fix it, or delete it to write a new one.") from None


def _wrote(path: Path, written: Baseline, previous: Baseline | None, failed: int) -> str:
    what = f"{_plural(written.total, 'problem')} in {_plural(written.dags, 'DAG')}"
    if previous is None:
        message = f"Wrote {what} to {path}"
    else:
        added = (written.counts - previous.counts).total()
        removed = (previous.counts - written.counts).total()
        message = f"Updated {path}: {what} ({added} added, {removed} removed)"
    if failed:
        verb = "was" if failed == 1 else "were"
        message += f"; {_plural(failed, 'file')} failed to load and {verb} left out"
    return message + "."


def _explain(check_id: str | None, out: TextIO, err: TextIO) -> int:
    from dagwick.core import registered_checks
    from dagwick.explain import explain_text, list_text

    specs = {s.id: s for s in registered_checks()}
    if check_id is None:
        out.write(list_text(specs.values()))
        return OK
    spec = specs.get(check_id.strip().lower())
    if spec is None:
        close = difflib.get_close_matches(check_id, specs, n=3)
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        print(f"dagwick: unknown check {check_id!r}.{hint}", file=err)
        print("Run `dagwick explain` to list every check.", file=err)
        return USAGE_ERROR
    out.write(explain_text(spec))
    return OK


def build_parser() -> argparse.ArgumentParser:
    """The command line: ``dagwick check``, ``dagwick explain`` and ``dagwick fix``."""
    parser = argparse.ArgumentParser(
        prog="dagwick", description="Grade Airflow DAGs and explain the checks."
    )
    parser.add_argument("--version", action="version", version=f"dagwick {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "check",
        help="score the DAGs in files or folders",
        description=(
            "Score the DAGs in the given files or folders with the same checks as the "
            "Airflow UI. The DAG files are imported, so their top-level code runs; "
            "this needs Airflow 3.1+. With --static, the files are only read, never "
            "imported, and Airflow isn't needed."
        ),
    )
    check.add_argument("paths", nargs="+", type=Path, help="DAG files or folders")
    check.add_argument(
        "--static",
        action="store_true",
        help=(
            "read the DAG files without importing them or Airflow (works on Airflow 2 "
            "and without Airflow); checks the source can't answer are skipped"
        ),
    )
    check.add_argument(
        "--config",
        type=Path,
        metavar="FILE",
        help=(
            "with --static: the airflow.cfg to read [dagwick] settings from "
            "(default: $AIRFLOW_HOME/airflow.cfg if it exists)"
        ),
    )
    check.add_argument(
        "--min-grade",
        choices=GRADES,
        type=str.upper,
        help="exit with status 1 if any DAG scores below this grade",
    )
    check.add_argument(
        "--format",
        choices=FORMATS,
        help=(
            "output format: text (default), json, github (annotations on the pull request "
            "in GitHub Actions) or sarif (SARIF 2.1.0 for GitHub code scanning)"
        ),
    )
    check.add_argument("--json", action="store_true", help="same as --format json")
    baselines = check.add_mutually_exclusive_group()
    baselines.add_argument(
        "--baseline",
        type=Path,
        metavar="FILE",
        help=(
            "report and fail only on problems that are not in this file (written with "
            "--write-baseline), and list the ones in it that are fixed"
        ),
    )
    baselines.add_argument(
        "--write-baseline",
        type=Path,
        metavar="FILE",
        help=(
            "record the problems found in this file, for --baseline; what it holds about "
            "DAGs this run did not check is kept"
        ),
    )
    baselines.add_argument(
        "--only-acks",
        action="store_true",
        help=(
            "list only the acknowledged checks and the expired acks, with their reasons, "
            "end dates and comment lines, to review them; the score and exit status do "
            "not change"
        ),
    )
    explain = sub.add_parser(
        "explain",
        help="explain why a check exists and how to fix it",
        description=(
            "Explain a check: why it matters, bad and good code, how to fix it and when "
            "it is fine to acknowledge. Without a check id, list every check. "
            "Does not need Airflow."
        ),
    )
    explain.add_argument("check_id", nargs="?", help="the check to explain, e.g. retries")
    fix = sub.add_parser(
        "fix",
        help="fix what can be fixed automatically",
        description=(
            "Fix problems in DAG files automatically. Shows a diff and exits with status 1 "
            "if there is something to fix; --write changes the files. The DAG files are "
            "only read, never imported or run."
        ),
    )
    fix.add_argument("paths", nargs="+", type=Path, help="DAG files or folders")
    fix.add_argument("--write", action="store_true", help="change the files")
    fix.add_argument(
        "--unsafe-fixes",
        action="store_true",
        help="also apply fixes that change what the DAG does (for example adding retries)",
    )
    return parser


def main(
    argv: Sequence[str] | None = None, out: TextIO = sys.stdout, err: TextIO = sys.stderr
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "explain":
        return _explain(args.check_id, out, err)

    missing = [str(p) for p in args.paths if not p.exists()]
    if missing:
        parser.error(f"no such file or folder: {', '.join(missing)}")

    if args.command == "check" and args.config is not None:
        if not args.static:
            parser.error("--config only works with --static (Airflow reads its own config)")
        if not args.config.is_file():
            parser.error(f"no such config file: {args.config}")

    if args.command == "check" and args.json:
        if args.format not in (None, "json"):
            parser.error(f"--json and --format {args.format} can't be used together")
        args.format = "json"

    if args.command == "fix":
        return _fix(args.paths, args.write, args.unsafe_fixes, out, err)

    return _check(args, out, err)


def _report(
    args: argparse.Namespace,
    reports: list[dict[str, Any]],
    errors: dict[str, str],
    found: list[output.Problem],
    compared: Comparison | None,
    out: TextIO,
    err: TextIO,
    no_dags: Sequence[str] = (),
) -> None:
    """Print the report in ``args.format``; with ``--baseline``, only the new problems."""
    from dagwick.output import github_notice

    if args.only_acks:
        _report_acks(args, reports, errors, out)
        return
    fixed = fixed_lines(compared.fixed, args.baseline) if compared else []
    if args.format == "json":  # the full report, plus which problems are new
        data: dict[str, Any] = {"dags": reports, "import_errors": errors}
        if args.static:
            data["no_dag_found"] = sorted(no_dags)
        if compared is not None:
            data["baseline"] = baseline_json(compared, args.baseline)
        json.dump(data, out, indent=2, default=str)
        out.write("\n")
    elif args.format in ("github", "sarif"):
        if compared is not None:
            is_new = set(compared.new)
            found = [p for p in found if p.diagnostic in is_new]
        write_machine_output(
            args.format, reports, errors, Path.cwd(), out, found, static=args.static
        )
        if fixed and args.format == "github":
            out.write(github_notice("Dagwick baseline", "\n".join(fixed)))
        elif fixed:
            print("\n".join(fixed), file=err)
    elif compared is not None:
        shown = only_new(reports, compared.new, args.min_grade)
        new, known = len(compared.new), compared.known
        render(
            reports,
            errors,
            args.min_grade,
            out,
            shown=shown,
            new=new,
            known=known,
            no_dags=no_dags,
            static=args.static,
        )
        for line in fixed:
            print(line, file=out)
        if flagged(shown):
            print(DISPUTE_HINT, file=err)
    else:
        render(reports, errors, args.min_grade, out, no_dags=no_dags, static=args.static)
        if flagged(reports):
            print(DISPUTE_HINT, file=err)


def _report_acks(
    args: argparse.Namespace, reports: list[dict[str, Any]], errors: dict[str, str], out: TextIO
) -> None:
    """``--only-acks``: the acknowledged checks and expired acks, in ``args.format``."""
    from dagwick import output
    from dagwick.core import registered_checks

    found = output.ack_entries(reports)
    if args.format == "json":
        data = {"dags": ack_json(found, reports), "import_errors": errors}
        json.dump(data, out, indent=2, default=str)
        out.write("\n")
    elif args.format == "github":
        out.write(output.github_acks(found, errors, Path.cwd(), static=args.static))
    elif args.format == "sarif":
        specs = {s.id: s for s in registered_checks()}
        log = output.sarif(reports, [], errors, Path.cwd(), specs, acks=found, static=args.static)
        json.dump(log, out, indent=2)
        out.write("\n")
    else:
        render_acks(found, reports, errors, args.min_grade, out, static=args.static)


def _load_static(
    args: argparse.Namespace, err: TextIO
) -> tuple[list[dict[str, Any]], dict[str, str], list[str]] | None:
    """``--static``: score the DAGs from their source, never importing Airflow.

    Returns the reports, the files that can't be read and the files with no DAG
    found, or None (after saying why) when the config file can't be read.
    """
    import configparser

    from dagwick import settings, static

    config = args.config if args.config is not None else settings.default_config_path()
    try:
        scoring = settings.scoring_from_file(config)
    except (OSError, UnicodeDecodeError, configparser.Error) as exc:
        print(f"dagwick: can't read the [dagwick] settings in {config}: {exc}", file=err)
        return None
    reports, loaded = static.score(args.paths, scoring)
    return reports, loaded.errors, loaded.no_dags


def _check(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    from dagwick import baseline

    # Read the baselines before the (slow) DAG files, so a mistake shows at once.
    writing = args.write_baseline is not None
    mode = baseline.STATIC if args.static else baseline.FULL
    try:
        known = baseline.read(args.baseline) if args.baseline is not None else None
        previous = _previous_baseline(args.write_baseline) if writing else None
    except baseline.BaselineError as exc:
        print(f"dagwick: {exc}", file=err)
        return USAGE_ERROR
    # A static run skips what a full one checks: comparing the two would call every
    # skipped problem fixed (or new), and merging them would mix the two.
    for path, read in ((args.baseline, known), (args.write_baseline, previous)):
        why = baseline.mismatch(read, mode, str(path)) if read is not None else None
        if why is not None:
            print(f"dagwick: {why}", file=err)
            return USAGE_ERROR

    no_dags: list[str] = []
    if args.static:
        loaded = _load_static(args, err)
        if loaded is None:
            return USAGE_ERROR
        reports, errors, no_dags = loaded
    elif not can_load_dags():
        print(NEEDS_AIRFLOW, file=err)
        return USAGE_ERROR
    else:
        os.environ.setdefault("AIRFLOW__CORE__LOAD_EXAMPLES", "False")
        with contextlib.redirect_stdout(sys.stderr):
            scored, errors = load(args.paths)
        reports = [report for _, report in scored]
    reports = with_mode(reports, mode)
    machine = args.format in ("github", "sarif") and not args.only_acks
    needed = known is not None or writing or machine
    found = problems(reports) if needed else []
    scope = baseline.Scope.of(reports, args.paths, errors)
    compared = None
    if known is not None:
        compared = baseline.compare([p.diagnostic for p in found], known, scope)
    _report(args, reports, errors, found, compared, out, err, no_dags)

    if writing:
        found_now = baseline.Baseline.of((p.diagnostic for p in found), mode)
        written = baseline.update(previous, found_now, scope)
        try:
            baseline.write(args.write_baseline, written)
        except OSError as exc:
            print(f"dagwick: can't write {args.write_baseline}: {exc.strerror or exc}", file=err)
            return USAGE_ERROR
        wrote = _wrote(args.write_baseline, written, previous, len(errors))
        print(wrote, file=out if args.format in (None, "text") else err)

    if errors:
        return LOAD_ERROR
    if compared is not None and compared.new:
        return NEW_PROBLEMS
    if any(below(r["grade"], args.min_grade) for r in reports):
        return BELOW_GRADE
    return OK


if __name__ == "__main__":
    sys.exit(main())
