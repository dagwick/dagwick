"""`dagwick check --baseline` and `--write-baseline` (#104): fail only on new problems."""

from __future__ import annotations

import io
import json
from pathlib import Path
from textwrap import dedent

import pytest

from dagwick import baseline, cli
from dagwick.baseline import Baseline, BaselineError, Entry, Scope
from dagwick.cli import BELOW_GRADE, LOAD_ERROR, NEW_PROBLEMS, OK, USAGE_ERROR, main
from dagwick.core import registered_checks
from dagwick.lint import Diagnostic

BASELINE = "dagwick-baseline.json"

# Every task of sales has a problem except `extract`'s timeout, so the timeout
# check names the tasks without one. No task of orders has a timeout.
SALES = """\
from datetime import datetime, timedelta

from airflow.providers.standard.operators.empty import EmptyOperator
from airflow.sdk import DAG

with DAG(
    "sales",
    schedule="@daily",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    tags=["sales"],
    default_args={"owner": "data", "retries": 2},
):
    extract = EmptyOperator(task_id="extract", execution_timeout=timedelta(minutes=5))
    load = EmptyOperator(task_id="load")
    extract >> load
"""
ORDERS = """\
from datetime import datetime, timedelta

from airflow.providers.standard.operators.empty import EmptyOperator
from airflow.sdk import DAG

with DAG(
    "orders",
    schedule="@daily",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    tags=["orders"],
    default_args={"owner": "finance", "retries": 1},
):
    EmptyOperator(task_id="invoice") >> EmptyOperator(task_id="send")
"""
NEW_TASK = ("    extract >> load\n", '    extract >> load >> EmptyOperator(task_id="publish")\n')
FIX_TIMEOUT = (
    '    tags=["sales"],\n',
    '    tags=["sales"],\n    dagrun_timeout=timedelta(hours=1),\n',
)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "dags").mkdir()
    (tmp_path / "dags" / "sales.py").write_text(SALES)
    (tmp_path / "dags" / "orders.py").write_text(ORDERS)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def no_dag_loading(monkeypatch):
    """Fail the test if the DAG files are loaded: a bad baseline must stop before that."""

    def load(paths):
        pytest.fail("the DAG files were loaded")

    monkeypatch.setattr(cli, "load", load)


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    code = main(["check", *args], out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def edit(path, change):
    old, new = change
    text = Path(path).read_text()
    assert old in text
    Path(path).write_text(text.replace(old, new))


def written(path=BASELINE):
    return json.loads(Path(path).read_text(encoding="utf-8"))["problems"]


def title(check_id):
    return next(s.title for s in registered_checks() if s.id == check_id)


# The whole command, on real DAG files ------------------------------------------------


def test_write_then_check_finds_nothing_new(repo):
    code, out, _ = run("dags", "--write-baseline", BASELINE)
    assert code == OK
    problems = written()
    assert out.splitlines()[-1] == f"Wrote {len(problems)} problems in 2 DAGs to {BASELINE}."
    assert {p["file"] for p in problems} == {"dags/sales.py", "dags/orders.py"}
    load = {"dag_id": "sales", "check": "execution_timeout", "item": "load"}
    assert {**load, "file": "dags/sales.py"} in problems  # the one task without a timeout

    code, out, err = run("dags", "--baseline", BASELINE)
    assert code == OK
    assert out == f"2 DAGs checked, 0 new problems, {len(problems)} already in the baseline\n"
    assert err == ""  # nothing is shown, so nothing to dispute


def test_moved_lines_are_not_new_problems(repo):
    run("dags", "--write-baseline", BASELINE)
    sales = repo / "dags" / "sales.py"
    sales.write_text("# Sales.\n\n# Every line of the DAG moves down.\n\n" + sales.read_text())
    code, out, _ = run("dags", "--baseline", BASELINE)
    assert code == OK, out
    assert ", 0 new problems," in out


def test_a_new_problem_fails_and_is_the_only_one_shown(repo):
    run("dags", "--write-baseline", BASELINE)
    edit("dags/sales.py", NEW_TASK)
    code, out, err = run("dags", "--baseline", BASELINE)
    assert code == NEW_PROBLEMS
    grade_line, check_line, item_line, summary = out.splitlines()
    assert grade_line.split()[2] == "sales"  # orders has nothing new, so it isn't shown
    assert check_line.strip().startswith(f"! {title('execution_timeout')}:")
    assert item_line.strip() == "publish"  # not `load`, which is in the baseline
    assert summary.startswith("2 DAGs checked, 1 new problem, ")
    assert "dispute.yml" in err


def test_fixed_problems_can_be_removed_from_the_baseline(repo):
    run("dags", "--write-baseline", BASELINE)
    edit("dags/sales.py", FIX_TIMEOUT)
    code, out, _ = run("dags", "--baseline", BASELINE)
    assert code == OK  # fixing a problem never fails
    assert (
        f"1 fixed problem can be removed from the baseline ({BASELINE}):\n"
        "       sales: dagrun_timeout\n"
        "To update it, run the same command with --write-baseline instead of --baseline.\n"
    ) in out

    before = (repo / BASELINE).read_text().splitlines()
    code, out, _ = run("dags", "--write-baseline", BASELINE)
    assert out.rstrip().endswith("(0 added, 1 removed).")
    after = (repo / BASELINE).read_text().splitlines()
    (removed,) = set(before) - set(after)
    assert '"dag_id": "sales", "check": "dagrun_timeout"' in removed
    assert set(after) < set(before)  # one line less, nothing else changed


def test_fixing_some_tasks_of_a_problem_with_every_task_is_not_new(repo):
    run("dags", "--write-baseline", BASELINE)
    whole = {"dag_id": "orders", "check": "execution_timeout", "file": "dags/orders.py"}
    assert whole in written()  # no task has a timeout: one problem, no task named
    timeout = 'task_id="invoice", execution_timeout=timedelta(minutes=5)'
    edit("dags/orders.py", ('task_id="invoice"', timeout))
    code, out, _ = run("dags", "--baseline", BASELINE)
    assert code == OK, out  # `send` is now named, but the baseline knew of it
    assert "can be removed" not in out  # `send` still has no timeout


def test_a_problem_that_spreads_to_every_task_is_new(repo):
    run("dags", "--write-baseline", BASELINE)
    edit("dags/sales.py", (", execution_timeout=timedelta(minutes=5)", ""))
    code, out, _ = run("dags", "--baseline", BASELINE)
    assert code == NEW_PROBLEMS
    assert ", 1 new problem," in out
    assert "can be removed" not in out  # `load` still has no timeout either


def test_pre_commit_compares_only_the_dags_it_is_given(repo):
    # The pre-commit hook runs `dagwick check` with its args, then the changed files.
    run("dags", "--write-baseline", BASELINE)
    edit("dags/sales.py", FIX_TIMEOUT)
    (repo / "dags" / "orders.py").unlink()

    code, out, _ = run("--baseline", BASELINE, "dags/sales.py")
    assert code == OK
    assert out.startswith("1 DAG checked, 0 new problems, ")
    assert "sales: dagrun_timeout" in out
    assert "orders" not in out  # not looked at, so not fixed either

    code, out, _ = run("dags", "--baseline", BASELINE)  # the whole folder: orders is gone
    removable = [line.strip() for line in out.splitlines() if line.startswith("       ")]
    orders = {p["check"] for p in written() if p["dag_id"] == "orders"}
    assert {f"orders: {check}" for check in orders} <= set(removable)


def test_write_baseline_on_one_file_keeps_the_other_dags(repo):
    run("dags", "--write-baseline", BASELINE)
    before = written()
    edit("dags/sales.py", NEW_TASK)
    edit("dags/sales.py", FIX_TIMEOUT)
    code, out, _ = run("dags/sales.py", "--write-baseline", BASELINE)
    assert code == OK
    expected = f"Updated {BASELINE}: {len(before)} problems in 2 DAGs (1 added, 1 removed)."
    assert out.splitlines()[-1] == expected
    after = written()
    assert [p for p in after if p["dag_id"] == "orders"] == [
        p for p in before if p["dag_id"] == "orders"
    ]
    publish = {"dag_id": "sales", "check": "execution_timeout", "item": "publish"}
    assert {**publish, "file": "dags/sales.py"} in after


def test_a_file_that_fails_to_load_keeps_its_problems(repo):
    run("dags", "--write-baseline", BASELINE)
    before = written()
    (repo / "dags" / "orders.py").write_text(ORDERS + "raise RuntimeError('boom')\n")

    code, out, _ = run("dags", "--baseline", BASELINE)
    assert code == LOAD_ERROR
    assert "orders:" not in out  # its problems are unknown, not fixed

    code, out, _ = run("dags", "--write-baseline", BASELINE)
    assert code == LOAD_ERROR
    assert out.rstrip().endswith("; 1 file failed to load and was left out.")
    assert written() == before


def test_min_grade_still_counts_with_a_baseline(repo):
    run("dags", "--write-baseline", BASELINE)
    code, out, _ = run("dags", "--baseline", BASELINE, "--min-grade", "A")
    assert code == BELOW_GRADE
    assert out.count("<- below A") == 2  # shown, though nothing is new, to say why it failed


def test_github_format_annotates_only_new_problems(repo):
    run("dags", "--write-baseline", BASELINE)
    edit("dags/sales.py", NEW_TASK)
    edit("dags/sales.py", FIX_TIMEOUT)
    code, out, err = run("dags", "--baseline", BASELINE, "--format", "github")
    assert code == NEW_PROBLEMS
    (annotation, notice) = out.splitlines()
    assert annotation.startswith("::warning file=dags/sales.py,")
    assert "`publish`" in annotation
    assert notice.startswith("::notice title=Dagwick baseline::1 fixed problem ")
    assert "sales: dagrun_timeout" in notice
    assert err == ""


def test_sarif_format_lists_only_new_problems(repo):
    run("dags", "--write-baseline", BASELINE)
    edit("dags/sales.py", NEW_TASK)
    edit("dags/sales.py", FIX_TIMEOUT)
    code, out, err = run("dags", "--baseline", BASELINE, "--format", "sarif")
    assert code == NEW_PROBLEMS
    (sarif_run,) = json.loads(out)["runs"]
    (result,) = sarif_run["results"]
    assert result["partialFingerprints"]["dagwickFinding/v1"].endswith("/publish")
    assert "sales: dagrun_timeout" in err  # people read stderr; the log stays valid


def test_json_format_marks_the_new_problems_in_the_full_report(repo):
    run("dags", "--write-baseline", BASELINE)
    edit("dags/sales.py", NEW_TASK)
    edit("dags/sales.py", FIX_TIMEOUT)
    code, out, _ = run("dags", "--baseline", BASELINE, "--json")
    assert code == NEW_PROBLEMS
    data = json.loads(out)
    assert {r["dag_id"] for r in data["dags"]} == {"sales", "orders"}  # the full report
    known = data["baseline"]
    (new,) = known["new"]
    assert (new["dag_id"], new["check"], new["item"]) == ("sales", "execution_timeout", "publish")
    assert new["file"].endswith("sales.py") and new["line"] > 1
    assert known["fixed"] == [
        {"dag_id": "sales", "check": "dagrun_timeout", "item": "", "count": 1}
    ]
    assert known["path"] == BASELINE and known["known"] == len(written()) - 1


def test_machine_formats_say_where_the_baseline_was_written_on_stderr(repo):
    code, out, err = run("dags", "--write-baseline", BASELINE, "--format", "sarif")
    assert code == OK
    json.loads(out)  # stdout stays a valid log
    assert err.startswith(f"Wrote {len(written())} problems in 2 DAGs to {BASELINE}.")


def test_the_baseline_never_holds_a_secret(repo):
    fake_key = "AK" + "IA" + "Q" * 16
    edit("dags/orders.py", ("with DAG(", f'API_TOKEN = "{fake_key}"\n\nwith DAG('))
    run("dags", "--write-baseline", BASELINE)
    text = (repo / BASELINE).read_text()
    assert '"check": "hardcoded_secrets", "item": "AWS access key id"' in text
    assert fake_key not in text


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, f"dagwick: {BASELINE} doesn't exist. Write it with --write-baseline."),
        (b"<<<<<<< HEAD\n", f"dagwick: {BASELINE} is not valid JSON: "),
        (b'{"version": 2, "problems": []}', "was written by a newer Dagwick. Upgrade to read it."),
        (b'{"version": 1, "problems": ["\xff"]}', f"dagwick: can't read {BASELINE}: 'utf-8' codec"),
    ],
)
def test_a_bad_baseline_stops_before_the_dags_load(repo, no_dag_loading, content, message):
    if content is not None:
        (repo / BASELINE).write_bytes(content)
    code, out, err = run("dags", "--baseline", BASELINE)
    assert code == USAGE_ERROR
    assert message in err and out == ""


def test_a_folder_is_not_a_baseline(repo, no_dag_loading):
    code, _, err = run("dags", "--baseline", "dags")
    assert code == USAGE_ERROR
    assert err.startswith("dagwick: can't read dags: ")


def test_a_baseline_that_cannot_be_written_fails_with_2(repo, monkeypatch):
    def write(path, known):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(baseline, "write", write)
    code, _, err = run("dags", "--write-baseline", BASELINE)
    assert code == USAGE_ERROR
    assert err.endswith(f"\ndagwick: can't write {BASELINE}: Permission denied\n")


def test_write_baseline_leaves_a_broken_file_alone(repo, no_dag_loading):
    conflict = '<<<<<<< HEAD\n{"version": 1, "problems": []}\n'
    (repo / BASELINE).write_text(conflict)
    code, _, err = run("dags", "--write-baseline", BASELINE)
    assert code == USAGE_ERROR
    assert err.rstrip().endswith("Fix it, or delete it to write a new one.")
    assert (repo / BASELINE).read_text() == conflict


@pytest.mark.parametrize(
    ("target", "message"),
    [("nowhere/b.json", "there is no folder nowhere."), ("dags", "it is a folder.")],
)
def test_write_baseline_needs_a_file_in_a_folder(repo, no_dag_loading, target, message):
    code, _, err = run("dags", "--write-baseline", target)
    assert code == USAGE_ERROR
    assert err == f"dagwick: can't write {target}: {message}\n"


def test_baseline_and_write_baseline_are_not_used_together(repo):
    with pytest.raises(SystemExit) as exc:
        run("dags", "--baseline", "a.json", "--write-baseline", "b.json")
    assert exc.value.code == USAGE_ERROR


# The baseline module ---------------------------------------------------------------


def diag(dag_id, check_id, subject="", *, path="dags/sales.py", line=1, item=""):
    return Diagnostic(
        path=path,
        line=line,
        col=1,
        code=check_id.upper(),
        message=f"{check_id} {subject}",
        check_id=check_id,
        dag_id=dag_id,
        subject=subject,
        item=item or subject,
    )


def scope(*dag_ids, paths=(), failed=()):
    return Scope(frozenset(dag_ids), tuple(paths), frozenset(failed))


def test_the_file_is_sorted_json_with_one_problem_per_line(tmp_path):
    etl, bi = str(tmp_path / "dags" / "etl.py"), str(tmp_path / "dags" / "bi.py")
    found = [
        diag("etl", "retries", "load", path=etl),
        diag("etl", "parse_time_variables", path=etl, line=9),
        diag("bi", "docs", path=bi),
        diag("etl", "parse_time_variables", path=etl, line=3),
    ]
    text = baseline.dumps(Baseline.of(found), tmp_path)
    assert text == dedent(
        """\
        {
          "version": 1,
          "mode": "full",
          "problems": [
            {"dag_id": "bi", "check": "docs", "file": "dags/bi.py"},
            {"dag_id": "etl", "check": "parse_time_variables", "count": 2, "file": "dags/etl.py"},
            {"dag_id": "etl", "check": "retries", "item": "load", "file": "dags/etl.py"}
          ]
        }
        """
    )
    assert baseline.loads(text, tmp_path) == Baseline.of(found)


def test_an_empty_baseline_is_still_a_baseline(tmp_path):
    text = baseline.dumps(Baseline(), tmp_path)
    assert text == '{\n  "version": 1,\n  "mode": "full",\n  "problems": []\n}\n'
    assert baseline.loads(text, tmp_path) == Baseline()


def test_text_that_utf8_cannot_hold_is_escaped(tmp_path):
    odd = Baseline.of([diag("d", "naming", "task_\ud800"), diag("d", "naming", "über_task")])
    text = baseline.dumps(odd, tmp_path)
    text.encode("utf-8")  # writable
    assert "über_task" in text and "\\ud800" in text
    assert baseline.loads(text, tmp_path).counts == odd.counts


def test_reading_accepts_a_byte_order_mark(tmp_path):
    path = tmp_path / BASELINE
    path.write_bytes(b"\xef\xbb\xbf" + baseline.dumps(Baseline(), tmp_path).encode())
    assert baseline.read(path) == Baseline()


def test_entries_read_as_dag_check_and_item():
    assert str(Entry("sales", "retries", "load")) == "sales: retries: load"
    assert str(Entry("sales", "dagrun_timeout")) == "sales: dagrun_timeout"


def test_problems_are_counted_and_the_last_ones_found_are_new():
    known = Baseline.of([diag("d", "v", line=3), diag("d", "v", line=7)])
    found = [diag("d", "v", line=30), diag("d", "v", line=40), diag("d", "v", line=50)]
    compared = baseline.compare(found, known, scope("d"))
    assert compared.new == [found[2]]
    assert compared.known == 2 and not compared.fixed

    compared = baseline.compare(found[:1], known, scope("d"))
    assert compared.fixed == {Entry("d", "v"): 1}


def test_a_problem_with_the_whole_dag_covers_its_tasks():
    known = Baseline.of([diag("d", "retries")])  # no task retries
    some = [diag("d", "retries", "load"), diag("d", "retries", "send")]  # now one task does
    compared = baseline.compare(some, known, scope("d"))
    assert compared.new == [] and compared.known == 2 and not compared.fixed

    known = Baseline.of(some)
    compared = baseline.compare([diag("d", "retries")], known, scope("d"))
    assert len(compared.new) == 1  # worse: now no task retries
    assert not compared.fixed  # and `load` and `send` still don't


def test_fixed_problems_are_only_those_the_run_looked_for(tmp_path):
    dags = tmp_path / "dags"
    known = Baseline.of(
        [
            diag("checked", "docs", path=str(dags / "a.py")),
            diag("deleted", "docs", path=str(dags / "gone.py")),
            diag("broken", "docs", path=str(dags / "broken.py")),
            diag("elsewhere", "docs", path=str(tmp_path / "plugins" / "p.py")),
        ]
    )
    known.counts[Entry("no_file", "docs")] += 1  # written by hand, without a file
    whole_folder = scope("checked", paths=[dags], failed=[dags / "broken.py"])
    compared = baseline.compare([], known, whole_folder)
    assert set(compared.fixed) == {Entry("checked", "docs"), Entry("deleted", "docs")}

    pre_commit = scope("checked", paths=[dags / "a.py"])  # one changed file
    assert set(baseline.compare([], known, pre_commit).fixed) == {Entry("checked", "docs")}


def test_update_keeps_what_the_run_did_not_cover(tmp_path):
    dags = tmp_path / "dags"
    previous = Baseline.of(
        [
            diag("sales", "docs", path=str(dags / "sales.py")),
            diag("orders", "docs", path=str(dags / "orders.py")),
            diag("gone", "docs", path=str(dags / "gone.py")),
        ]
    )
    found = Baseline.of([diag("sales", "retries", "load", path=str(dags / "sales.py"))])
    one_file = scope("sales", paths=[dags / "sales.py"])
    assert set(baseline.update(previous, found, one_file).counts) == {
        Entry("sales", "retries", "load"),
        Entry("orders", "docs"),
        Entry("gone", "docs"),
    }
    whole_folder = scope("sales", "orders", paths=[dags])
    assert set(baseline.update(previous, found, whole_folder).counts) == {
        Entry("sales", "retries", "load")
    }
    assert baseline.update(None, found, whole_folder) == found


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "is not valid JSON"),
        ('{"version": 1, "problems": [{"dag_id": "d", "check": "c"},]}', "is not valid JSON"),
        ("[" * 100_000, "is not valid JSON"),
        ('{"version": 1, "problems": [{"count": 1' + "0" * 5000 + "}]}", "is not valid JSON"),
        ("[]", 'it has no "problems" list'),
        ('{"version": 1}', 'it has no "problems" list'),
        ('{"version": 1, "problems": {}}', 'it has no "problems" list'),
        ('{"problems": []}', 'its "version" is not 1'),
        ('{"version": "1", "problems": []}', 'its "version" is not 1'),
        ('{"version": true, "problems": []}', 'its "version" is not 1'),
        ('{"version": 2, "problems": []}', "was written by a newer Dagwick"),
        ('{"version": 1, "problems": [[]]}', "problem 1 is not a JSON object"),
        ('{"version": 1, "problems": [{"dag_id": "d"}]}', 'needs a "dag_id" and a "check"'),
        ('{"version": 1, "problems": [{"dag_id": "", "check": "c"}]}', 'needs a "dag_id"'),
        ('{"version": 1, "problems": [{"dag_id": "d", "check": "c", "item": 1}]}', '"item"'),
        ('{"version": 1, "problems": [{"dag_id": "d", "check": "c", "count": 0}]}', '"count"'),
        ('{"version": 1, "problems": [{"dag_id": "d", "check": "c", "count": true}]}', '"count"'),
        ('{"version": 1, "problems": [{"dag_id": "d", "check": "c", "count": 1.5}]}', '"count"'),
        ('{"version": 1, "problems": [{"dag_id": "d", "check": "c", "file": ""}]}', '"file"'),
        ('{"version": 1, "problems": [{"dag_id": "d", "check": "c", "file": 1}]}', '"file"'),
    ],
)
def test_anything_but_a_baseline_is_refused(tmp_path, text, message):
    with pytest.raises(BaselineError) as exc:
        baseline.loads(text, tmp_path, "b.json")
    assert str(exc.value).startswith("b.json")
    assert message in str(exc.value)
