"""Static mode (`dagwick check --static`): DAGs read from the source, never imported."""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest
from conftest import DAGS, needs_airflow

from dagwick import cli, static
from dagwick.core import NOT_VISIBLE, Category, Context, NotVisible, check, score_dag
from dagwick.settings import Scoring, read_config_file, scoring_from_file

# The checks that read only the source, the dag_id and the task_ids: static mode must
# give the same status as the loaded DAG.
SOURCE_CHECKS = (
    "hardcoded_secrets",
    "parse_time_variables",
    "dynamic_start_date",
    "file_name",
    "naming",
)
STATIC_ONLY_SKIP = ("parse_time", "sensor_slots", "deadline_alerts", "current_imports")
# The checks that need literal values from the file (#195).
LITERAL_CHECKS = (
    "owner",
    "tags",
    "docs",
    "schedule",
    "catchup",
    "auto_pause",
    "max_active_runs",
    "dagrun_timeout",
    "retries",
    "execution_timeout",
    "failure_alerts",
    "retry_alerts",
    "depends_on_past",
    "decomposition",
    "isolated_tasks",
)

# One file per way of defining a DAG, plus the problems the source checks look for.
GOLDEN = {
    "with_dag.py": """
        from datetime import datetime

        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG

        with DAG("with_dag", schedule=None, start_date=datetime(2026, 1, 1)):
            EmptyOperator(task_id="extract") >> EmptyOperator(task_id="LoadRows")
        """,
    "dag_call.py": """
        from datetime import datetime

        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG, Variable

        BUCKET = Variable.get("bucket", default="raw")
        dag = DAG(dag_id="Dag_Call", schedule=None, default_args={"start_date": datetime.now()})
        EmptyOperator(task_id="load", dag=dag)
        """,
    "decorated.py": """
        import pendulum

        from airflow.sdk import dag, task

        PASSWORD = "hunter2-correct-horse"

        @dag(schedule=None, start_date=pendulum.today("UTC"))
        def decorated():
            @task
            def Extract():
                return 1

            Extract()

        decorated()
        """,
    "named_elsewhere.py": """
        from airflow.sdk import DAG
        from airflow.providers.standard.operators.empty import EmptyOperator

        DAG_ID = "daily_sales"

        with DAG(DAG_ID, schedule=None):
            EmptyOperator(task_id="load")
        """,
    "two_dags.py": """
        from datetime import datetime

        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG

        with DAG("first_dag", schedule=None, start_date=datetime(2026, 1, 1)):
            EmptyOperator(task_id="Bad-Name")

        with DAG("second_dag", schedule=None):
            EmptyOperator(task_id="good_name")
        """,
    "factory.py": """
        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG

        for name in ("orders", "payments"):
            with DAG(f"sync_{name}", schedule=None):
                EmptyOperator(task_id="sync")
        """,
}


# One file per kind of literal value static mode reads (#195), each loadable by Airflow 3.
LITERAL_GOLDEN = {
    "good_dag.py": '''
        """Loads the daily orders into the warehouse. Owned by the data team."""

        from datetime import timedelta

        import pendulum

        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG, chain


        def alert(context):
            print("failed", context)


        DEFAULT_ARGS = {
            "owner": "data-team",
            "retries": 2,
            "retry_delay": timedelta(minutes=5),
            "execution_timeout": timedelta(minutes=30),
            "on_failure_callback": alert,
            "on_retry_callback": [alert],
        }

        with DAG(
            "good_dag",
            schedule="0 3 * * *",
            start_date=pendulum.datetime(2026, 1, 1, tz="UTC"),
            catchup=False,
            max_active_runs=1,
            max_consecutive_failed_dag_runs=3,
            dagrun_timeout=pendulum.duration(hours=2),
            tags=["sales", "ingest"],
            doc_md=__doc__,
            default_args=DEFAULT_ARGS,
        ):
            extract = EmptyOperator(task_id="extract")
            load = EmptyOperator(task_id="load")
            check = EmptyOperator(task_id="check", depends_on_past=True)
            report = EmptyOperator(task_id="report")
            extract >> [load, check]
            chain([load, check], report)
        ''',
    "bad_dag.py": """
        from datetime import datetime

        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG

        with DAG(
            "bad_dag",
            schedule="@daily",
            start_date=datetime(2026, 1, 1),
            catchup=True,
            max_active_runs=16,
            max_consecutive_failed_dag_runs=0,
            tags=[],
            description="Loads orders.",
            default_args={
                "owner": "airflow",
                "retries": 0,
                "execution_timeout": None,
                "depends_on_past": True,
                "email_on_failure": False,
                "email_on_retry": False,
            },
        ) as dag:
            first = EmptyOperator(task_id="first")
            second = EmptyOperator(task_id="second")
            third = EmptyOperator(task_id="third")
            lonely = EmptyOperator(task_id="lonely")
            first >> second
            third.set_upstream(second)
        """,
    "taskflow_dag.py": '''
        from datetime import timedelta

        import pendulum

        from airflow.sdk import dag, task, task_group


        @dag(
            schedule=None,
            start_date=pendulum.datetime(2026, 1, 1, tz="UTC"),
            tags=["orders"],
            default_args={
                "owner": "data-team",
                "retries": 1,
                "execution_timeout": timedelta(minutes=10),
                "email": "team@example.com",
                "email_on_failure": True,
                "email_on_retry": True,
            },
        )
        def taskflow_dag():
            """Orders, the TaskFlow way."""

            @task
            def extract():
                return 1

            @task(retries=0)
            def transform(number):
                return number

            @task_group
            def publish(rows):
                @task
                def save(saved):
                    return saved

                @task
                def notify():
                    return None

                save(rows) >> notify()

            publish(transform(extract()))


        taskflow_dag()
        ''',
    "loop_dag.py": """
        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG

        with DAG(
            "loop_dag",
            schedule="@hourly",
            catchup=False,
            max_active_runs=1,
            default_args={"retries": 2, "owner": "data-team"},
            tags=["tables"],
        ):
            start = EmptyOperator(task_id="start")
            for table in ("orders", "customers"):
                start >> EmptyOperator(task_id=f"load_{table}")
        """,
    "made_args.py": """
        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG


        def make_args():
            return {"owner": "data-team", "retries": 3}


        with DAG("made_args", schedule="@daily", catchup=False, default_args=make_args()):
            EmptyOperator(task_id="a") >> EmptyOperator(task_id="b")
        """,
    "single_task.py": """
        from airflow.providers.standard.operators.empty import EmptyOperator
        from airflow.sdk import DAG

        with DAG("single_task", schedule=None, default_args={"owner": "ops"}):
            EmptyOperator(task_id="only")
        """,
}


@pytest.fixture(autouse=True)
def no_airflow_cfg(tmp_path_factory, monkeypatch):
    """Static mode reads $AIRFLOW_HOME/airflow.cfg: point it at an empty folder."""
    monkeypatch.setenv("AIRFLOW_HOME", str(tmp_path_factory.mktemp("airflow_home")))
    for option in ("DISABLED_CHECKS", "WEIGHTS", "GRADES"):
        monkeypatch.delenv(f"AIRFLOW__DAGWICK__{option}", raising=False)


@pytest.fixture
def golden(tmp_path):
    folder = tmp_path / "dags"
    folder.mkdir()
    for name, source in GOLDEN.items():
        (folder / name).write_text(dedent(source).lstrip())
    return folder


def write(tmp_path: Path, source: str, name: str = "my_dag.py") -> Path:
    path = tmp_path / name
    path.write_text(dedent(source).lstrip())
    return path


def statuses(report):
    return {c["id"]: c["status"] for c in report["checks"]}


def static_reports(*paths: Path):
    reports, _loaded = static.score(list(paths), Scoring())
    return {r["dag_id"]: r for r in reports}


def run(*args):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(args), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


# --- finding DAGs -----------------------------------------------------------------------


def found(source: str) -> static.Found:
    return static.find_dags(ast.parse(dedent(source)))


def test_with_dag_dag_call_and_called_dag_function_are_found():
    result = found(
        """
        with DAG("a"):
            pass
        b = DAG(dag_id="b")
        @dag
        def c():
            pass
        @dag(dag_id="d_id")
        def d():
            pass
        @dag.dag()
        def never_called():
            pass
        c()
        d()
        """
    )
    assert [d.dag_id for d in result.dags] == ["a", "b", "c", "d_id"]
    assert result.dags[1].var == "b"
    assert result.unresolved == 0


def test_dag_ids_built_at_parse_time_are_counted_not_guessed():
    result = found(
        """
        NAME = "x"
        NAME = "y"
        for team in TEAMS:
            DAG(f"sync_{team}")
        DAG(NAME)
        DAG()
        @dag(dag_id=make_id())
        def built():
            pass
        built()
        @asset(schedule="@daily")
        def raw_orders():
            pass
        """
    )
    assert result.dags == []
    assert result.unresolved == 5


def test_a_module_constant_names_the_dag():
    result = found('DAG_ID: str = "sales"\nwith DAG(DAG_ID):\n    pass\n')
    assert [d.dag_id for d in result.dags] == ["sales"]


def test_tasks_belong_to_the_dag_around_them_or_the_one_they_name():
    source = dedent(
        """
        with DAG("first") as first:
            EmptyOperator(task_id="a")
        second = DAG("second")
        EmptyOperator(task_id="b", dag=second)
        EmptyOperator(task_id="b", dag=first)
        EmptyOperator(task_id="nobody")
        EmptyOperator(task_id="unknown", dag=other)
        @dag
        def third():
            @task(task_id="c")
            def anything():
                pass
            anything()
        third()
        """
    )
    tree = ast.parse(source)
    tasks = static.tasks_by_dag(tree, static.find_dags(tree))
    assert {k: [t.task_id for t in v] for k, v in tasks.items()} == {
        "first": ["a", "b"],
        "second": ["b"],
        "third": ["c"],
    }


def test_in_a_one_dag_file_every_task_is_the_dags():
    tree = ast.parse('dag = DAG("only")\nEmptyOperator(task_id="t", dag=dag)\nmake(task_id="u")\n')
    tasks = static.tasks_by_dag(tree, static.find_dags(tree))
    assert [t.task_id for t in tasks["only"]] == ["t", "u"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('DAG("d", start_date=datetime(2026, 1, 1))', "set"),
        ('DAG("d", start_date=None)', None),
        ('DAG("d", default_args={"start_date": START})', "set"),
        ('DAG("d", default_args={"start_date": None})', None),
        ('ARGS = {"start_date": START}\nDAG("d", default_args=ARGS)', "set"),
        ('DAG("d", default_args={"owner": "me"})', "missing"),
        ('DAG("d", default_args=shared_args())', "missing"),
        ('DAG("d")', "missing"),
    ],
)
def test_start_date_as_far_as_the_file_shows(source, expected):
    tree = ast.parse(source)
    (definition,) = static.find_dags(tree).dags
    value = static.start_date(definition, static.Locator(source))
    if expected == "set":
        assert isinstance(value, static.InSource)
        assert "start_date" in repr(value)
    elif expected is None:
        assert value is None
    else:
        assert value is static._MISSING


def test_a_bare_dag_decorator_has_no_start_date_in_the_file():
    source = "@dag\ndef d():\n    pass\nd()\n"
    (definition,) = static.find_dags(ast.parse(source)).dags
    assert static.start_date(definition, static.Locator(source)) is static._MISSING


# --- the stand-in ------------------------------------------------------------------------


def test_the_stand_in_raises_not_visible_for_what_it_does_not_know():
    dag = static.StaticDag("d", "d.py", [static.StaticTask("t")])
    assert (dag.dag_id, dag.fileloc, dag.task_ids) == ("d", "d.py", ["t"])
    with pytest.raises(NotVisible):
        _ = dag.schedule
    with pytest.raises(NotVisible):
        getattr(dag, "catchup", False)  # a default doesn't hide it
    with pytest.raises(NotVisible):
        _ = dag.start_date
    with pytest.raises(NotVisible):
        _ = dag.tasks[0].retries
    with pytest.raises(AttributeError):
        _ = dag.__wrapped__
    assert "StaticDag d" in repr(dag) and "StaticTask t" in repr(dag.tasks[0])


def test_what_the_source_cannot_show_is_skip_never_fail(tmp_path):
    path = write(
        tmp_path,
        """
        from airflow.sdk import DAG
        from airflow.providers.standard.operators.empty import EmptyOperator

        from common import DAG_ARGS, SCHEDULE, more_tasks

        with DAG("my_dag", schedule=SCHEDULE, **DAG_ARGS):
            EmptyOperator(task_id="only_task")
            more_tasks()
        """,
    )
    report = static_reports(path)["my_dag"]
    checks = {c["id"]: c for c in report["checks"]}
    assert not [c for c in checks.values() if c["status"] in ("fail", "warn")]
    ran = {i for i, c in checks.items() if c["status"] != "skip"}
    assert ran == {"hardcoded_secrets", "parse_time_variables", "file_name"}
    assert checks["dynamic_start_date"]["message"] == NOT_VISIBLE  # no start_date in the file
    for check_id in ("schedule", "tags", "dagrun_timeout", "auto_pause", "docs"):
        assert checks[check_id]["message"] == NOT_VISIBLE  # **DAG_ARGS may set them
    for check_id in ("owner", "retries", "decomposition", "isolated_tasks", "naming"):
        assert checks[check_id]["message"] == static.TASKS_WHY  # more_tasks() may add some
    for check_id in STATIC_ONLY_SKIP:
        assert checks[check_id]["status"] == "skip"
        assert "Static mode" in checks[check_id]["message"]
    assert report["grade"] == "A"


def test_a_check_that_crashes_on_the_stand_in_is_skip_in_static_mode_only(monkeypatch):
    from dagwick import core

    monkeypatch.setattr(core, "_REGISTRY", {})
    monkeypatch.setattr(core, "_plugins_loaded", True)
    monkeypatch.setattr(core, "registered_checks", lambda: list(core._REGISTRY.values()))

    @check(id="unknown_attr", title="a", category=Category.STRUCTURE, weight=1, fix="f")
    def unknown_attr(dag):
        return dag.schedule  # NotVisible: SKIP in both modes

    @check(id="crashes", title="b", category=Category.STRUCTURE, weight=1, fix="f")
    def crashes(dag):
        return dag.dag_id.missing  # AttributeError: a crash in full mode

    dag = static.StaticDag("d", "d.py")
    found = {
        c["id"]: c["message"] for c in score_dag(dag, Context(static=True), Scoring())["checks"]
    }
    assert found == {"unknown_attr": NOT_VISIBLE, "crashes": NOT_VISIBLE}
    found = {c["id"]: c["message"] for c in score_dag(dag, Context(), Scoring())["checks"]}
    assert found == {
        "unknown_attr": NOT_VISIBLE,
        "crashes": "This check could not run on this DAG.",
    }


# --- same file, both modes ---------------------------------------------------------------


def _airflow_example_dags() -> list[Path]:
    if not cli.can_load_dags():
        return []
    spec = importlib.util.find_spec("airflow.example_dags")
    if spec is None or not spec.submodule_search_locations:
        return []
    return [Path(next(iter(spec.submodule_search_locations)))]


def _example_files() -> list[Path]:
    """Airflow's example DAGs (when the test Airflow ships them) and the demo DAGs."""
    folders = [*_airflow_example_dags(), DAGS]
    return [file for folder in folders for file in cli.python_files([folder])]


def _cases() -> list:
    cases = [pytest.param("golden", name, id=f"golden/{name}") for name in GOLDEN]
    cases += [pytest.param("literal", name, id=f"literal/{name}") for name in LITERAL_GOLDEN]
    cases += [
        pytest.param("file", file, id=f"{file.parent.name}/{file.name}")
        for file in _example_files()
    ]
    return cases


@needs_airflow
@pytest.mark.parametrize(("kind", "case"), _cases())
def test_a_static_result_is_the_loaded_one_or_skip(tmp_path, kind, case):
    """Static mode on the same file: every check gives the loaded DAG's status, or SKIP.

    The checks that only read the source always run (naming may SKIP when tasks are
    hidden), so they must agree exactly; never a different PASS, WARN or FAIL.
    """
    if kind == "file":
        file = case
    else:
        source = (GOLDEN if kind == "golden" else LITERAL_GOLDEN)[case]
        file = write(tmp_path, source, case)
    from airflow.exceptions import SerializationError

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            scored, _errors = cli.load([file])
    except SerializationError:  # needs a plugin the test Airflow doesn't have
        pytest.skip("Airflow can't serialize this DAG here")
    full = {report["dag_id"]: statuses(report) for _, report in scored}
    seen = {dag_id: statuses(r) for dag_id, r in static_reports(file).items()}
    for dag_id in full.keys() & seen.keys():
        for check_id, status in seen[dag_id].items():
            loaded = full[dag_id][check_id]
            if check_id in SOURCE_CHECKS and check_id != "naming":
                assert status == loaded, (dag_id, check_id)
            else:
                assert status in (loaded, "skip"), (dag_id, check_id, loaded, status)


def test_the_literal_checks_run_on_the_golden_dags(tmp_path):
    """Not all SKIP: the literal fixtures exercise each of the 15 checks in static mode."""
    for name, source in LITERAL_GOLDEN.items():
        write(tmp_path, source, name)
    reports = static_reports(tmp_path)
    ran: dict[str, set[str]] = {}
    for report in reports.values():
        for check_id, status in statuses(report).items():
            if status != "skip":
                ran.setdefault(check_id, set()).add(status)
    for check_id in LITERAL_CHECKS:
        assert ran.get(check_id, set()) - {"pass"}, check_id  # some DAG doesn't pass it
        assert "pass" in ran[check_id], check_id
    good = statuses(reports["good_dag"])
    assert {c: good[c] for c in LITERAL_CHECKS} == dict.fromkeys(LITERAL_CHECKS, "pass")


def test_the_source_checks_on_the_golden_dags(golden):
    reports = static_reports(golden)
    assert statuses(reports["Dag_Call"])["parse_time_variables"] == "fail"
    assert statuses(reports["Dag_Call"])["dynamic_start_date"] == "fail"
    assert statuses(reports["decorated"])["hardcoded_secrets"] == "fail"
    assert statuses(reports["decorated"])["dynamic_start_date"] == "fail"
    assert statuses(reports["with_dag"])["naming"] == "warn"
    assert statuses(reports["daily_sales"])["file_name"] == "warn"
    assert statuses(reports["first_dag"])["file_name"] == "skip"
    assert statuses(reports["first_dag"])["naming"] == "warn"
    assert statuses(reports["second_dag"])["naming"] == "pass"


@needs_airflow
def test_most_airflow_example_dags_are_compared():
    from airflow.exceptions import SerializationError

    files = _example_files()
    if len(files) < 20:
        pytest.skip("this Airflow doesn't ship its example DAGs")
    compared = 0
    for file in files:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scored, _errors = cli.load([file])
        except SerializationError:
            continue
        compared += len({r["dag_id"] for _, r in scored} & set(static_reports(file)))
    assert compared > 20


# --- loading files -----------------------------------------------------------------------


def test_files_without_a_static_dag_are_listed_not_errors(golden, tmp_path):
    write(golden, "def helper():\n    return 1\n", "helpers.py")  # not a DAG file at all
    write(golden, "this is ( not python  # airflow dag\n", "broken.py")
    loaded = static.load([golden])
    assert loaded.no_dags == [str(golden / "factory.py")]
    assert list(loaded.errors) == [str(golden / "broken.py")]
    assert "SyntaxError" in loaded.errors[str(golden / "broken.py")]
    assert len(loaded.dags) == 6


def test_unreadable_files_are_errors(tmp_path):
    (tmp_path / "latin1_dag.py").write_bytes(b"# airflow dag \xff\n")
    loaded = static.load([tmp_path])
    assert "UnicodeDecodeError" in loaded.errors[str(tmp_path / "latin1_dag.py")]


def test_paths_are_shown_as_given(golden, monkeypatch):
    monkeypatch.chdir(golden.parent)
    loaded = static.load([Path("dags")])
    assert {dag.fileloc for dag, _ in loaded.dags} >= {"dags/with_dag.py", "dags/two_dags.py"}


def test_the_same_dag_id_twice_is_scored_once(tmp_path):
    path = write(tmp_path, 'from airflow import DAG\nDAG("twice")\nDAG("twice")\n')
    loaded = static.load([path])
    assert [dag.dag_id for dag, _ in loaded.dags] == ["twice"]
    assert loaded.dags[0][1].dags_in_file == 1


# --- settings without Airflow ------------------------------------------------------------


def test_dagwick_settings_come_from_the_config_file(tmp_path, monkeypatch):
    cfg = tmp_path / "airflow.cfg"
    cfg.write_text(
        "[core]\ndags_folder = %(AIRFLOW_HOME)s/dags\n"
        "[dagwick]\ndisabled_checks = naming\nweights = file_name:9\n"
    )
    scoring = scoring_from_file(cfg)
    assert scoring.disabled == frozenset({"naming"})
    assert scoring.weights == {"file_name": 9}
    monkeypatch.setenv("AIRFLOW__DAGWICK__WEIGHTS", "file_name:4")  # the environment wins
    assert scoring_from_file(cfg).weights == {"file_name": 4}
    assert read_config_file(None)["disabled_checks"] is None


def test_a_config_without_a_dagwick_section_uses_the_defaults(tmp_path):
    cfg = tmp_path / "airflow.cfg"
    cfg.write_text("[core]\nload_examples = False\n")
    assert scoring_from_file(cfg) == Scoring()


# --- the command line --------------------------------------------------------------------


def test_check_static_grades_a_folder(golden):
    code, out, _err = run("check", "--static", str(golden))
    assert code == cli.OK
    assert f"-      {golden / 'factory.py'}\n       no DAG found statically" in out
    assert "  Dag_Call  (" in out
    assert out.strip().splitlines()[-1] == (
        "6 DAGs checked, no DAG found statically in 1 file (static mode)"
    )


def test_min_grade_works_on_the_static_grade(golden):
    code, out, _err = run("check", "--static", str(golden), "--min-grade", "B")
    assert code == cli.BELOW_GRADE
    assert "<- below B" in out
    path = write(golden.parent, LITERAL_GOLDEN["good_dag.py"], "good_dag.py")
    assert run("check", "--static", str(path), "--min-grade", "A")[0] == cli.OK


def test_static_json_lists_the_files_without_a_dag(golden):
    code, out, _err = run("check", "--static", str(golden), "--json")
    data = json.loads(out)
    assert data["no_dag_found"] == [str(golden / "factory.py")]
    assert data["import_errors"] == {}
    assert {r["dag_id"] for r in data["dags"]} >= {"with_dag", "decorated"}
    assert code == cli.OK


def test_static_syntax_errors_exit_with_2(tmp_path):
    write(tmp_path, "from airflow import DAG\nDAG('x'\n", "broken_dag.py")
    code, out, _err = run("check", "--static", str(tmp_path))
    assert code == cli.LOAD_ERROR
    assert out.startswith(f"ERROR  {tmp_path / 'broken_dag.py'}\n")


def test_static_reads_the_config_given_or_airflow_home(golden, tmp_path, monkeypatch):
    path = str(golden / "with_dag.py")
    cfg = tmp_path / "custom.cfg"
    cfg.write_text("[dagwick]\ndisabled_checks = naming\n")
    _code, out, _err = run("check", "--static", path, "--json", "--config", str(cfg))
    assert "naming" not in statuses(json.loads(out)["dags"][0])

    home = tmp_path / "home"
    home.mkdir()
    (home / "airflow.cfg").write_text("[dagwick]\ndisabled_checks = file_name\n")
    monkeypatch.setenv("AIRFLOW_HOME", str(home))
    _code, out, _err = run("check", "--static", path, "--json")
    found = statuses(json.loads(out)["dags"][0])
    assert "file_name" not in found and "naming" in found


def test_a_broken_config_is_a_usage_error(golden, tmp_path):
    cfg = tmp_path / "airflow.cfg"
    cfg.write_text("no section header\n")
    code, _out, err = run("check", "--static", str(golden), "--config", str(cfg))
    assert code == cli.USAGE_ERROR
    assert "can't read the [dagwick] settings" in err


@pytest.mark.parametrize("args", [("--config", "airflow.cfg"), ("--static", "--config", "nope")])
def test_config_needs_static_and_an_existing_file(golden, tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "airflow.cfg").write_text("[dagwick]\n")
    with pytest.raises(SystemExit) as exc:
        run("check", str(golden), *args)
    assert exc.value.code == cli.USAGE_ERROR


def test_without_static_and_without_airflow_the_hint_exits_2(golden, monkeypatch):
    monkeypatch.setitem(sys.modules, "airflow", None)  # import airflow raises ImportError
    assert cli.airflow_version() is None
    code, out, err = run("check", str(golden))
    assert code == cli.USAGE_ERROR
    assert out == ""
    assert err.strip() == cli.NEEDS_AIRFLOW
    assert "dagwick check --static" in err


@pytest.mark.parametrize(
    ("version", "loads"),
    [("2.10.5", False), ("3.0.6", False), ("3.1.0", True), ("3.4.0.dev0", True), ("dev", True)],
)
def test_full_mode_needs_airflow_3_1(golden, monkeypatch, version, loads):
    # A stand-in Airflow, so this runs with any Airflow installed or none.
    monkeypatch.setitem(sys.modules, "airflow", SimpleNamespace(__version__=version))
    assert cli.can_load_dags() is loads
    if not loads:
        code, _out, err = run("check", str(golden / "with_dag.py"))
        assert (code, err.strip()) == (cli.USAGE_ERROR, cli.NEEDS_AIRFLOW)


NO_AIRFLOW = """
import builtins, importlib, sys

# None in sys.modules makes any "import airflow..." raise ImportError, and every
# attempt is noted, so even an import that the code catches and ignores fails the test.
tried = []

def watch(real):
    def watched(name, *args, **kwargs):
        if name == "airflow" or name.startswith("airflow."):
            tried.append(name)
        return real(name, *args, **kwargs)
    return watched

builtins.__import__ = watch(builtins.__import__)
importlib.import_module = watch(importlib.import_module)
sys.modules["airflow"] = None
from dagwick.cli import main
code = main(sys.argv[1:])
assert not tried, f"tried to import {sorted(set(tried))}"
sys.exit(code)
"""


def without_airflow(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the dagwick command line with airflow blocked in sys.modules."""
    return subprocess.run(
        [sys.executable, "-c", NO_AIRFLOW, *args], capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("fmt", ["text", "json", "github", "sarif"])
def test_the_static_path_never_imports_airflow(golden, tmp_path, fmt):
    baseline = tmp_path / "baseline.json"
    cfg = tmp_path / "airflow.cfg"
    cfg.write_text("[dagwick]\ndisabled_checks = naming\n")
    args = ["check", "--static", str(golden), "--format", fmt, "--config", str(cfg)]
    done = without_airflow(*args, "--write-baseline", str(baseline))
    assert done.returncode == cli.OK, done.stderr
    done = without_airflow(*args, "--baseline", str(baseline), "--min-grade", "F")
    assert done.returncode == cli.OK, done.stderr + done.stdout


def test_the_no_airflow_guard_notices_a_caught_import(golden):
    """Without --static, Dagwick tries "import airflow" (and catches the error to show the
    hint): the guard above must notice that, or it would prove nothing."""
    done = without_airflow("check", str(golden))
    assert done.returncode != cli.OK
    assert cli.NEEDS_AIRFLOW in done.stderr
    assert "tried to import ['airflow']" in done.stderr
