"""Static mode: literal DAG and task values read from the source (#195)."""

from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path
from textwrap import dedent

import pytest

from dagwick import static
from dagwick._literal import MISSING, Evaluator, Names, Unknown
from dagwick.core import NOT_VISIBLE, NotVisible
from dagwick.settings import Scoring


@pytest.fixture(autouse=True)
def no_airflow_cfg(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("AIRFLOW_HOME", str(tmp_path_factory.mktemp("airflow_home")))
    for option in ("DISABLED_CHECKS", "WEIGHTS", "GRADES"):
        monkeypatch.delenv(f"AIRFLOW__DAGWICK__{option}", raising=False)


def checks(tmp_path: Path, source: str, dag_id: str | None = None) -> dict[str, dict]:
    """The static report's checks, by id, for the one DAG (or ``dag_id``) in ``source``."""
    path = tmp_path / "my_dag.py"
    path.write_text(dedent(source).lstrip())
    reports, _loaded = static.score([path], Scoring())
    (report,) = [r for r in reports if dag_id in (None, r["dag_id"])]
    return {c["id"]: c for c in report["checks"]}


def status(found: dict[str, dict]) -> dict[str, str]:
    return {check_id: c["status"] for check_id, c in found.items()}


def read(source: str) -> dict[str, tuple[list[static.StaticTask], dict]]:
    tree = ast.parse(dedent(source))
    return static.read_dags(tree, static.find_dags(tree))


def dag(source: str, dag_id: str | None = None) -> static.StaticDag:
    found = read(source)
    dag_id = dag_id or next(iter(found))
    tasks, kwargs = found[dag_id]
    return static.StaticDag(dag_id, "my_dag.py", tasks, **kwargs)


def edges(source: str) -> dict[str, set[str]]:
    """Each task's downstream task ids."""
    return {t.task_id: t.downstream_task_ids for t in dag(source).tasks}


HEADER = """
from alerts import notify
from datetime import datetime, timedelta

import pendulum
from airflow.providers.standard.operators.empty import EmptyOperator
from airflow.sdk import DAG, chain, chain_linear, cross_downstream, dag, task, task_group
"""


# --- the three cases the issue names ------------------------------------------------------


def test_values_from_an_imported_default_args_are_skip(tmp_path):
    found = checks(
        tmp_path,
        HEADER
        + """
from common.settings import DEFAULT_ARGS

with DAG("my_dag", schedule="@daily", catchup=False, default_args=DEFAULT_ARGS):
    EmptyOperator(task_id="extract") >> EmptyOperator(task_id="load")
""",
    )
    for check_id in ("owner", "retries", "execution_timeout", "failure_alerts", "retry_alerts"):
        assert found[check_id]["status"] == "skip", check_id
        assert found[check_id]["message"] == NOT_VISIBLE
    # What the DAG call itself shows still runs.
    assert status(found)["schedule"] == "pass"
    assert status(found)["catchup"] == "pass"
    assert status(found)["decomposition"] == "pass"
    assert status(found)["isolated_tasks"] == "pass"


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        ('schedule_interval="@daily"', "pass"),
        ("schedule_interval=timedelta(hours=1)", "pass"),
        ("schedule_interval=None", "warn"),
        ('timetable=CronTriggerTimetable("0 3 * * *", timezone="UTC")', "pass"),
        ("timetable=NullTimetable()", "warn"),
        ('schedule=[Asset("s3://orders")]', "pass"),
        ('schedule=Asset("a") | Asset("b")', "pass"),
        ("schedule=SCHEDULE", "pass"),
        ("schedule=pick_schedule()", "skip"),
        ("schedule=[]", "skip"),
        ("schedule=settings.SCHEDULE", "skip"),
    ],
)
def test_schedule_and_the_airflow_2_names(tmp_path, argument, expected):
    found = checks(
        tmp_path,
        f"""
from airflow import DAG
SCHEDULE = "@hourly"

with DAG("my_dag", {argument}, catchup=False):
    pass
""",
    )
    assert found["schedule"]["status"] == expected
    if expected == "warn":
        assert found["catchup"]["status"] == "skip"  # not scheduled, as when loaded


def test_tasks_made_in_a_loop_are_skip(tmp_path):
    found = checks(
        tmp_path,
        HEADER
        + """
with DAG("my_dag", schedule="@daily", catchup=False, default_args={"retries": 0}):
    start = EmptyOperator(task_id="start")
    for table in ("orders", "customers"):
        start >> EmptyOperator(task_id=f"load_{table}")
""",
    )
    for check_id in ("retries", "decomposition", "isolated_tasks", "naming", "owner"):
        assert found[check_id]["status"] == "skip", check_id
        assert found[check_id]["message"] == static.TASKS_WHY
    assert status(found)["schedule"] == "pass"


# --- which tasks are visible ---------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        'for i in range(3):\n    EmptyOperator(task_id="t")',
        'if FLAG:\n    EmptyOperator(task_id="t")',
        "[EmptyOperator(task_id=name) for name in NAMES]",
        "make_tasks()",
        "EmptyOperator(task_id=TASK_ID)",
        "MyOperator()",
        "extract()\nextract()",  # two tasks: extract, extract__1
        "extract.override(task_id='other')()",
        "helper(extract)",  # a @task function passed on: who calls it?
        "chain(*steps)",
        'x = task(task_id="run")(lambda: 1)',
    ],
)
def test_task_lists_that_are_not_visible(body):
    source = (
        HEADER
        + "@task\ndef extract():\n    return 1\n"
        + 'with DAG("d"):\n'
        + "".join(f"    {line}\n" for line in dedent(body).splitlines())
    )
    with pytest.raises(NotVisible) as exc:
        _ = dag(source).tasks
    assert exc.value.why == static.TASKS_WHY


def test_a_dag_made_by_a_function_is_not_scored_but_a_helper_hides_tasks():
    source = (
        HEADER
        + """
def add_tasks(dag):
    EmptyOperator(task_id="helper_task", dag=dag)

with DAG("d") as d:
    EmptyOperator(task_id="t")
add_tasks(d)
"""
    )
    with pytest.raises(NotVisible):
        _ = dag(source).tasks


def test_visible_task_lists():
    source = (
        HEADER
        + """
LOGGER = logging.getLogger(__name__)
with DAG("d", start_date=pendulum.datetime(2026, 1, 1)) as d:
    LOGGER.info("building")
    a = EmptyOperator(task_id="a")
    b = EmptyOperator.partial(task_id="b").expand(x=[1, 2])

    @task
    def c(value):
        return value

    @task
    def never_called():
        return 1

    with TaskGroup("grp", prefix_group_id=True):
        EmptyOperator(task_id="inner")
    with TaskGroup("flat", prefix_group_id=False):
        EmptyOperator(task_id="flat_inner")
    a >> b >> c(1)
d.doc_md = "Docs."
"""
    )
    assert [t.task_id for t in dag(source).tasks] == ["a", "b", "grp.inner", "flat_inner", "c"]
    assert dag(source).doc_md == "Docs."


def test_tasks_in_a_task_group_function_called_once():
    source = (
        HEADER
        + """
@task_group(group_id="load")
def loading():
    EmptyOperator(task_id="orders")

@dag
def d():
    loading()
d()
"""
    )
    assert [t.task_id for t in dag(source).tasks] == ["load.orders"]
    twice = source.replace("    loading()\n", "    loading()\n    loading()\n")
    with pytest.raises(NotVisible):
        _ = dag(twice).tasks
    unknown_id = source.replace('group_id="load"', "group_id=GROUP")
    with pytest.raises(NotVisible):
        _ = dag(unknown_id).tasks


def test_a_task_without_a_dag_in_a_two_dag_file_hides_both():
    source = (
        HEADER
        + """
with DAG("first"):
    EmptyOperator(task_id="a")
with DAG("second"):
    EmptyOperator(task_id="b")
EmptyOperator(task_id="nobody")
"""
    )
    for dag_id in ("first", "second"):
        with pytest.raises(NotVisible):
            _ = dag(source, dag_id).tasks


def test_the_same_task_id_twice_hides_the_tasks():
    with pytest.raises(NotVisible):
        _ = dag('with DAG("d"):\n    E(task_id="t")\n    E(task_id="t")\n').tasks


def test_naming_still_warns_on_a_visible_bad_name(tmp_path):
    found = checks(
        tmp_path,
        HEADER
        + """
with DAG("my_dag"):
    EmptyOperator(task_id="Bad-Name")
    for i in range(2):
        EmptyOperator(task_id=f"t{i}")
""",
    )
    assert found["naming"]["status"] == "warn"
    assert found["decomposition"]["status"] == "skip"


# --- task arguments --------------------------------------------------------------------


def test_task_arguments_come_from_the_task_its_groups_and_the_dag():
    source = (
        HEADER
        + """
ARGS = {"owner": "data", "retries": 1, "execution_timeout": timedelta(minutes=5)}
with DAG("d", default_args=ARGS):
    a = EmptyOperator(task_id="a", retries="3", owner="alice")
    with TaskGroup("g", default_args={"retries": 2, "on_retry_callback": notify}):
        b = EmptyOperator(task_id="b", default_args={"owner": "bob"})

    @task(execution_timeout=None, on_failure_callback=[notify])
    def c():
        return 1

    c()
"""
    )
    a, b, c = dag(source).tasks
    assert (a.owner, a.retries, a.execution_timeout) == ("alice", 3, timedelta(minutes=5))
    assert (b.owner, b.retries, b.has_on_retry_callback) == ("bob", 2, True)
    assert (c.owner, c.retries, c.execution_timeout) == ("data", 1, None)
    assert (c.has_on_failure_callback, a.has_on_failure_callback) == (True, False)
    assert (a.depends_on_past, a.wait_for_downstream, a.email) == (False, False, None)
    assert dag(source).owner == "alice, bob, data"


@pytest.mark.parametrize(
    ("task", "attr", "why"),
    [
        ('E(task_id="t")', "retries", "default_task_retries"),
        ('E(task_id="t")', "owner", "default_owner"),
        ('E(task_id="t")', "execution_timeout", "default_task_execution_timeout"),
        ('E(task_id="t")', "email_on_failure", "default_email_on_failure"),
        ('E(task_id="t", retries=RETRIES)', "retries", None),
        ('E(task_id="t", retries=None)', "retries", None),
        ('E(task_id="t", retries=True)', "retries", None),
        ('E(task_id="t", execution_timeout=60)', "execution_timeout", None),
        ('E(task_id="t", owner=1)', "owner", None),
        ('E(task_id="t", on_failure_callback=make_callback())', "has_on_failure_callback", None),
        ('E(task_id="t", on_failure_callback="name")', "has_on_failure_callback", None),
        ('E(task_id="t", on_failure_callback=undefined_name)', "has_on_failure_callback", None),
        ('E(task_id="t", **TASK_ARGS)', "retries", None),
        ('E(task_id="t", default_args=make_args())', "retries", None),
    ],
)
def test_task_arguments_that_are_not_known(task, attr, why):
    source = f'from x import RETRIES, TASK_ARGS\nwith DAG("d"):\n    {task}\n'
    (found,) = dag(source).tasks
    with pytest.raises(NotVisible) as exc:
        getattr(found, attr)
    if why is None:
        assert exc.value.why is None
    else:
        assert why in exc.value.why and "config" in exc.value.why


@pytest.mark.parametrize(
    ("callback", "expected"),
    [
        ("None", False),
        ("[]", False),
        ("notify", True),
        ("lambda context: None", True),
        ("[notify, other]", True),
        ("SlackNotifier(text='x')", True),
        ("partial(notify, channel='x')", True),
        ("callbacks.notify", True),
        ("CALLBACKS", True),
        ("NO_CALLBACK", False),
    ],
)
def test_callbacks(callback, expected):
    source = (
        "from alerts import notify, other, SlackNotifier, callbacks\n"
        "CALLBACKS = [notify]\nNO_CALLBACK = None\n"
        f'with DAG("d", on_failure_callback={callback}):\n    E(task_id="t")\n'
    )
    assert dag(source).has_on_failure_callback is expected


def test_a_task_overridden_at_its_call_has_unknown_arguments():
    source = (
        HEADER
        + """
@dag(default_args={"retries": 1})
def d():
    @task
    def t():
        return 1
    t.override(retries=0)()
d()
"""
    )
    (found,) = dag(source).tasks
    with pytest.raises(NotVisible):
        _ = found.retries


def test_a_default_args_changed_after_it_is_written_is_unknown():
    source = 'ARGS = {"retries": 1}\nARGS["retries"] = 0\nwith DAG("d", default_args=ARGS):\n'
    (found,) = dag(source + '    E(task_id="t")\n').tasks
    with pytest.raises(NotVisible):
        _ = found.retries
    built = 'with DAG("d", default_args={**BASE, "retries": 2}):\n    E(task_id="t")\n'
    (found,) = dag(built).tasks
    assert found.retries == 2
    with pytest.raises(NotVisible):
        _ = found.owner  # BASE may set it


def test_emails_need_an_address_before_the_flag_matters(tmp_path):
    found = checks(
        tmp_path,
        HEADER
        + """
with DAG("my_dag", default_args={"owner": "x"}):
    EmptyOperator(task_id="a") >> EmptyOperator(task_id="b")
""",
    )
    # No email and no callback: nothing alerts, whatever default_email_on_failure says.
    assert status(found)["failure_alerts"] == "fail"
    assert status(found)["retry_alerts"] == "warn"


# --- DAG arguments ---------------------------------------------------------------------


def test_dag_arguments(tmp_path):
    found = checks(
        tmp_path,
        """
from airflow.sdk import DAG
TIMEOUT = 3 * 60

with DAG(
    "my_dag",
    schedule="@daily",
    catchup=True,
    max_active_runs=2,
    max_consecutive_failed_dag_runs=3,
    dagrun_timeout=timedelta(minutes=TIMEOUT // 2, seconds=-30),
    tags=("b", "a"),
    description="One line.",
):
    pass
""",
    )
    assert status(found) | {} == status(found)
    expected = {
        "catchup": "warn",
        "max_active_runs": "pass",
        "auto_pause": "pass",
        "dagrun_timeout": "pass",
        "tags": "pass",
        "docs": "warn",
        "decomposition": "warn",
    }
    assert {k: status(found)[k] for k in expected} == expected
    assert found["tags"]["message"] == "Tags: a, b."
    assert found["dagrun_timeout"]["message"] == "Runs time out after 1:29:30."


def test_missing_dag_arguments_whose_default_depends_on_airflow(tmp_path):
    found = checks(tmp_path, 'from airflow import DAG\nwith DAG("my_dag"):\n    pass\n')
    assert found["schedule"]["message"] == static.SCHEDULE_WHY
    assert "Airflow 2" in found["schedule"]["message"]
    assert found["catchup"]["status"] == "skip"
    found = checks(
        tmp_path, 'from airflow import DAG\nwith DAG("my_dag", schedule="@daily"):\n    pass\n'
    )
    assert found["catchup"]["message"] == static.CATCHUP_WHY
    assert "max_active_runs_per_dag" in found["max_active_runs"]["message"]
    assert "max_consecutive_failed_dag_runs_per_dag" in found["auto_pause"]["message"]
    # Missing ones whose default is the same everywhere are known.
    assert status(found)["dagrun_timeout"] == "fail"
    assert status(found)["tags"] == "fail"
    assert status(found)["docs"] == "fail"


def test_dag_arguments_that_are_not_known():
    source = 'with DAG("d", "a description", tags=TAGS, catchup=flag(), **EXTRA):\n    pass\n'
    found = dag(source)
    for attr in ("tags", "catchup", "dagrun_timeout", "timetable", "doc_md", "default_args"):
        with pytest.raises(NotVisible):
            getattr(found, attr)
    later = 'd = DAG("d", tags=["a"])\nd.tags = ["b"]\nd.catchup = True\nd.catchup = False\n'
    found = dag(later)
    assert found.tags == ["b"]
    with pytest.raises(NotVisible):
        _ = found.catchup  # set twice: which one counts depends on the code path
    augmented = 'd = DAG("d", tags=["a"])\nd.tags += ["b"]\n'
    with pytest.raises(NotVisible):
        _ = dag(augmented).tags


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        ("", "Orders, the TaskFlow way."),
        ('doc_md="Explicit."', "Explicit."),
        ("doc_md=None", "Orders, the TaskFlow way."),
        ("doc_md=__doc__", "Module docs."),
    ],
)
def test_doc_md_from_the_dag_function_docstring(argument, expected):
    source = f'''
"""Module docs."""
@dag({argument})
def d():
    """Orders, the TaskFlow way."""
d()
'''
    assert dag(source).doc_md == expected


def test_default_args_as_a_mapping():
    found = dag('with DAG("d", default_args=dict(retries=1, owner=OWNER)):\n    pass\n')
    args = found.default_args
    assert (args["retries"], args.get("missing", 5), len(args), sorted(args)) == (
        1,
        5,
        2,
        ["owner", "retries"],
    )
    with pytest.raises(NotVisible):
        args.get("owner")
    spread = dag('with DAG("d", default_args={**BASE}):\n    pass\n').default_args
    with pytest.raises(NotVisible):
        len(spread)
    with pytest.raises(NotVisible):
        list(spread)
    with pytest.raises(NotVisible):
        spread.get("retries")


def test_depends_on_past_from_default_args(tmp_path):
    found = checks(
        tmp_path,
        HEADER
        + """
with DAG(
    "my_dag",
    schedule="@daily",
    catchup=False,
    default_args={"depends_on_past": True, "owner": "x"},
):
    EmptyOperator(task_id="a") >> EmptyOperator(task_id="b")
""",
    )
    assert found["depends_on_past"]["status"] == "warn"
    assert found["depends_on_past"]["items"] == ["line 12: depends_on_past=True"]


# --- dependencies ----------------------------------------------------------------------


def test_dependencies_in_every_form():
    source = (
        HEADER
        + """
with DAG("d"):
    a = EmptyOperator(task_id="a")
    b = EmptyOperator(task_id="b")
    c = EmptyOperator(task_id="c")
    d = EmptyOperator(task_id="d")
    e = EmptyOperator(task_id="e")
    f = EmptyOperator(task_id="f")
    g = EmptyOperator(task_id="g")
    h = EmptyOperator(task_id="h")
    a >> [b, c]
    d << c
    e.set_upstream(d)
    e.set_downstream([f])
    chain(f, [g, h])
    cross_downstream([g], [h])
    chain_linear(h, a)
"""
    )
    assert edges(source) == {
        "a": {"b", "c"},
        "b": set(),
        "c": {"d"},
        "d": {"e"},
        "e": {"f"},
        "f": {"g", "h"},
        "g": {"h"},
        "h": {"a"},
    }


def test_chain_pairs_lists_of_the_same_length():
    source = (
        HEADER
        + """
with DAG("d"):
    a = EmptyOperator(task_id="a")
    b = EmptyOperator(task_id="b")
    c = EmptyOperator(task_id="c")
    d = EmptyOperator(task_id="d")
    chain([a, b], [c, d])
"""
    )
    assert edges(source) == {"a": {"c"}, "b": {"d"}, "c": set(), "d": set()}


def test_taskflow_results_and_task_groups_are_dependencies():
    source = (
        HEADER
        + """
@dag
def d():
    @task
    def extract():
        return 1

    @task
    def load(value):
        return value

    @task
    def report():
        return 1

    @task_group
    def publish(rows):
        @task
        def save(saved):
            return saved
        save(rows)

    start = EmptyOperator(task_id="start")
    data = extract()
    loaded = load(data)
    start >> publish(loaded) >> report()
d()
"""
    )
    assert edges(source) == {
        "start": {"publish.save"},  # a task group stands for its first tasks
        "extract": {"load"},
        "load": {"publish.save"},
        "publish.save": {"report"},
        "report": set(),
    }


def test_a_task_group_returning_a_task_is_that_task():
    source = (
        HEADER
        + """
@dag
def d():
    @task_group
    def grp():
        first = EmptyOperator(task_id="first")
        last = EmptyOperator(task_id="last")
        first >> last
        return last

    grp() >> EmptyOperator(task_id="after")
d()
"""
    )
    assert edges(source)["grp.last"] == {"after"}
    assert edges(source)["grp.first"] == {"grp.last"}


def test_a_with_task_group_in_a_dependency_stands_for_its_first_and_last_tasks():
    source = (
        HEADER
        + """
with DAG("d"):
    start = EmptyOperator(task_id="start")
    with TaskGroup("g") as group:
        one = EmptyOperator(task_id="one")
        two = EmptyOperator(task_id="two")
        one >> two
    end = EmptyOperator(task_id="end")
    start >> group >> end
"""
    )
    assert edges(source) == {"start": {"g.one"}, "g.one": {"g.two"}, "g.two": {"end"}, "end": set()}


@pytest.mark.parametrize(
    "line",
    [
        "a >> Label('why') >> b",
        "a >> by_name['b']",
        "t = a\nt = b\nt >> a",  # t is bound twice: which task?
        "chain([a, b], [a, b, b])",
        "cross_downstream([a])",
        "a.set_upstream(b, c)",
        "dag.set_dependency('a', 'b')",
        "EmptyOperator(task_id='c', env={'x': a.output})",  # an operator's XComArg
        "1 << 4",
    ],
)
def test_dependencies_that_are_not_visible(tmp_path, line):
    source = (
        HEADER
        + 'with DAG("my_dag", default_args={"owner": "x"}) as dag:\n'
        + '    a = EmptyOperator(task_id="a")\n'
        + '    b = EmptyOperator(task_id="b")\n'
        + "".join(f"    {part}\n" for part in line.splitlines())
    )
    found = dag(source)
    with pytest.raises(NotVisible) as exc:
        _ = found.tasks[0].upstream_task_ids
    assert exc.value.why == static.EDGES_WHY


def test_an_isolated_task_warns_and_unknown_edges_skip(tmp_path):
    source = (
        HEADER
        + """
with DAG("my_dag", default_args={"owner": "x"}):
    a = EmptyOperator(task_id="a")
    b = EmptyOperator(task_id="b")
    c = EmptyOperator(task_id="c")
    d = EmptyOperator(task_id="d")
    a >> b >> c
"""
    )
    found = checks(tmp_path, source)
    assert found["isolated_tasks"]["status"] == "warn"
    assert found["isolated_tasks"]["items"] == ["d"]
    found = checks(tmp_path, source + "    d >> other_dag_task\n")
    assert found["isolated_tasks"]["status"] == "skip"
    assert found["isolated_tasks"]["message"] == static.EDGES_WHY


# --- the literal evaluator -------------------------------------------------------------


def evaluate(expr: str, module: str = "") -> object:
    tree = ast.parse(dedent(module) + f"\n__value__ = {expr}\n")
    value = tree.body[-1].value
    return Evaluator(tree).literal(value)


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("1 + 2 * 3", 7),
        ("-5", -5),
        ("+5", 5),
        ("not True", False),
        ("'a' + 'b'", "ab"),
        ("7 // 2 + 7 % 2 - 1.5 / 3", 3.5),
        ("[1, (2, 3), {4}]", [1, (2, 3), {4}]),
        ("{'a': 1, **{'b': 2}}", {"a": 1, "b": 2}),
        ("dict(a=1)", {"a": 1}),
        ("timedelta(1, 30)", timedelta(days=1, seconds=30)),
        ("datetime.timedelta(hours=1) * 2", timedelta(hours=2)),
        ("pendulum.duration(minutes=NUMBER)", timedelta(minutes=5)),
        ("duration(weeks=1)", timedelta(weeks=1)),
        ("NUMBER", 5),
        ("ALIAS", 5),
        ("__doc__", "The module."),
    ],
)
def test_literal_values(expr, expected):
    module = '"""The module."""\nNUMBER = 5\nALIAS: int = NUMBER\n'
    assert evaluate(expr, module) == expected


@pytest.mark.parametrize(
    "expr",
    [
        "imported",
        "f()",
        "TWICE",
        "CHANGED",
        "LOOPED",
        "[*items]",
        "{**unknown}",
        "dict(base, a=1)",
        "dict(**base)",
        "f'{x}'",
        "-'x'",
        "1 / 0",
        "'a' * 3",
        "2 ** 8",
        "pendulum.duration(months=1)",
        "timedelta(days=x)",
        "timedelta(True)",
        "timedelta(days=10**10)",
        "timedelta(**kw)",
        "other.duration(days=1)",
        "SELF",
    ],
)
def test_values_that_are_not_literal(expr):
    module = """
    from somewhere import imported
    TWICE = 1
    TWICE = 2
    CHANGED = {"a": 1}
    CHANGED.update(b=2)
    for LOOPED in range(3):
        pass
    SELF = SELF
    """
    with pytest.raises(Unknown):
        evaluate(expr, module)


def test_names_bound_once_and_what_changes_them():
    tree = ast.parse(
        dedent(
            """
            import os.path
            A = 1
            B = {}
            B["k"] = 1
            C = 1
            C += 1
            D = 1
            del D
            E = 1
            def f(E):
                global G
            G = 1
            t = make()
            t.doc_md = "x"
            try:
                pass
            except ValueError as H:
                pass
            H = 1
            """
        )
    )
    names = Names(tree)
    assert names.value("A") is not None
    assert names.value("B") is None and names.bound("B") is not None  # same dict, changed
    assert names.value("t") is None and names.bound("t") is not None
    for name in ("C", "D", "E", "G", "H", "os"):
        assert names.bound(name) is None, name
    assert names.counts["os"] == 1


def test_dict_entries_with_spreads():
    tree = ast.parse("X = 1")
    ev = Evaluator(tree)
    entries = ev.entries(ast.parse("{**base, 'a': 1}", mode="eval").body)
    assert entries.get("a").value == 1
    with pytest.raises(Unknown):
        entries.get("b")
    closed = ev.entries(ast.parse("{'a': 1}", mode="eval").body)
    assert closed.get("b") is MISSING
    with pytest.raises(Unknown):
        ev.entries(ast.parse("make()", mode="eval").body)
    with pytest.raises(Unknown):
        ev.entries(None)
