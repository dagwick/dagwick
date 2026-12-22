# Lint and fix your DAGs

Dagwick is a linter for Airflow DAGs. The same 24 checks run in two places:

- **On your DAG files**, with the `dagwick` command: on your machine, in
  pre-commit and in CI, before a DAG is merged.
- **Inside Airflow**, as a grade on every DAG and a fleet page, once the plugin
  is installed (see the [README](../README.md#setup)).

| Command | What it does | Needs Airflow | Runs DAG code |
| --- | --- | --- | --- |
| `dagwick check` | Grades DAG files A–F and lists what to fix | yes, 3.1+ | yes, like Airflow's DAG processor |
| `dagwick check --static` | The same, for the checks the source can answer | no (works on Airflow 2) | no, it only reads the files |
| `dagwick fix` | Fixes what can be fixed automatically | only to fix imports | no, it only reads the files |
| `dagwick explain` | Explains why a check exists | no | no |

## Install

In the environment where you develop or test DAGs, next to the Airflow version
you deploy:

```bash
pip install dagwick
```

`dagwick check` imports the DAG files, so it needs Airflow 3.1+ and everything
your DAGs import. `dagwick check --static` only reads the files and needs no
Airflow, so it also works on Airflow 2. `dagwick fix` reads the new import paths
from Airflow, so without Airflow it fixes everything except imports.
`dagwick explain` needs nothing.

## Check

```bash
dagwick check dags/                   # grade every DAG in the folder
dagwick check dags/ --min-grade C     # exit 1 if any DAG is below C
dagwick check dags/my_dag.py --json   # the full report as JSON (same as --format json)
dagwick check --static dags/          # read the files without importing them or Airflow
```

`--static` reads the files without importing them or Airflow, so it works on
Airflow 2 and in CI jobs without Airflow. It runs fewer checks; see
[Static mode](#static-mode-airflow-2-or-no-airflow).

Each problem comes with how to fix it. Problems `dagwick fix` can fix are
marked `[dagwick fix]`, or `[dagwick fix --unsafe-fixes]` when the fix changes
what the DAG does. In a repository that already has many problems, record them
in a [baseline](#adopt-it-in-an-existing-repository) and fail only on new ones.

## Static mode: Airflow 2, or no Airflow

`dagwick check` loads every DAG through Airflow, so it needs Airflow 3.1+ and
everything your DAGs import. Most teams are still on Airflow 2, and many CI
jobs don't install Airflow at all. For them there is `--static`:

```bash
pip install dagwick              # no dependencies: it doesn't install Airflow
dagwick check --static dags/     # read the files, never import them
```

Static mode reads each file with Python's `ast`, the way `dagwick fix` does. It
never imports a DAG file or Airflow, never runs DAG code and needs nothing but
Dagwick, so it runs the same with Airflow 2.x, Airflow 3 or no Airflow at all.
CI tests it without Airflow and on Airflow 2.10 and 2.11.

Without `--static`, when Airflow isn't installed or is older than 3.1,
`dagwick check` exits with status 2 and suggests `--static`. It never falls back
on its own: a grade must not change meaning with what happens to be installed.

### What it can see

It finds the DAGs written in the file: `DAG(...)`, `with DAG(...)` and called
`@dag` functions, with a literal dag_id. For each, it reads:

- **The source itself**, as the loaded checks do: secrets, `Variable.get` at
  the top level, a `start_date` that moves, the file name and the names.
- **Literal values** in the `DAG(...)` call or `@dag(...)` (including the
  Airflow 2 names `schedule_interval` and `timetable`), its `default_args`,
  each task's own call or `@task(...)`, and the `default_args` of its task
  groups. A value counts when it is a literal, a name assigned once in the
  file, `timedelta(...)` or `pendulum.duration(...)`.
- **Dependencies** from `>>`, `<<`, `set_upstream` / `set_downstream`,
  `chain`, `chain_linear`, `cross_downstream` and TaskFlow results passed to a
  task.

### What it can't see

Anything that only exists once Python runs the file:

- a value imported from another module (a shared `default_args`, say),
  returned by a function or passed with `**kwargs`;
- tasks made in a loop, under a condition or by a helper function;
- dag_ids built when the file is parsed: a DAG factory is listed as "no DAG
  found statically", not checked;
- Airflow's config (`airflow.cfg`), the installed providers and operator
  classes, and how long the file takes to parse.

**Static mode never fails a check on something it can't see.** A check whose
answer is outside the file is SKIP, with a message that says why ("not visible
in the source"), and the grade is over the checks that ran. On the same file, a
static result is always the loaded result or SKIP, never a different PASS,
WARN or FAIL; a test compares the two on every Airflow example DAG.

### Which checks run

| Check | In static mode | Reads |
| --- | --- | --- |
| `hardcoded_secrets` | runs | the source |
| `parse_time_variables` | runs | the source |
| `dynamic_start_date` | runs | the source |
| `file_name` | runs | the file name and the dag_ids in it |
| `naming` | runs | the dag_id and the literal task_ids |
| `tags` | runs | `tags` |
| `docs` | runs | `doc_md`, `description`, the `@dag` function's docstring |
| `dagrun_timeout` | runs | `dagrun_timeout` |
| `failure_alerts` | runs | `on_failure_callback`, `email`, `email_on_failure` |
| `retry_alerts` | runs | `on_retry_callback`, `email`, `email_on_retry` |
| `depends_on_past` | runs | `depends_on_past`, `wait_for_downstream` |
| `decomposition` | runs | the tasks |
| `isolated_tasks` | runs | the tasks and their dependencies |
| `owner` | runs when the file sets it | `owner` |
| `retries` | runs when the file sets it | `retries` |
| `execution_timeout` | runs when the file sets it | `execution_timeout` |
| `max_active_runs` | runs when the file sets it | `max_active_runs` |
| `auto_pause` | runs when the file sets it | `max_consecutive_failed_dag_runs` |
| `schedule` | runs when the file sets it | `schedule` (or `schedule_interval`, `timetable`) |
| `catchup` | runs when the file sets it | `catchup` |
| `parse_time` | SKIP | needs a parse |
| `sensor_slots` | SKIP | needs the task classes |
| `deadline_alerts` | SKIP | an Airflow 3.1+ feature |
| `current_imports` | SKIP | the installed Airflow's deprecations; Ruff's `AIR3` rules cover Airflow 2 → 3 imports |

Task values come from the task, then its task groups' `default_args`, then the
DAG's `default_args`. Any check is SKIP when a value it needs isn't visible (see
above), or when the file may make tasks it doesn't show. A missing argument
with a fixed default, like no `tags` or no `dagrun_timeout`, is a real WARN or
FAIL, as in a full run. "Runs when the file sets it" is for the arguments whose
default isn't fixed, explained next.

### Why a missing `schedule` or `catchup` is SKIP

Some arguments have no fixed default: Airflow fills them in from its config,
or the default changed between Airflow 2 and 3.

- **`schedule`:** a DAG without one runs daily on Airflow 2 and never on its
  own on Airflow 3. Static mode doesn't know which Airflow runs the file.
- **`catchup`:** without it, Airflow uses `[scheduler] catchup_by_default`
  from `airflow.cfg` (`True` on Airflow 2, `False` on Airflow 3).
- **`retries`, `owner`, `execution_timeout`, `max_active_runs` and
  `max_consecutive_failed_dag_runs`** also come from `airflow.cfg` when the
  file leaves them out.

A full run sees the value Airflow filled in; static mode would have to guess,
and a wrong guess is a false failure. So these are SKIP ("isn't set in the
file") until the file sets them, for example `schedule="@daily"` or
`catchup=False`. Writing them out is good practice anyway: the DAG then means
the same on every Airflow and with every `airflow.cfg`.

### Settings and output

The `[dagwick]` settings (`disabled_checks`, `weights`, `grades`) come from
`$AIRFLOW_HOME/airflow.cfg` if it exists, or the file given with `--config`,
and from `AIRFLOW__DAGWICK__*` environment variables. Static mode reads the
file itself; it doesn't need Airflow to.

A static grade is not a full one, so every output says which it is. The text
output gives each DAG's mode and how many checks ran, and ends the summary with
`(static mode)`:

```text
A   95.0  my_dag  (dags/my_dag.py)  static, 17 of 24 checks
1 DAG checked (static mode)
```

`--format json` gives each DAG `"mode"` (`"static"` or `"full"`),
`"checks_run"` (the checks that weren't skipped, which the grade is over) and
`"checks_total"`. `--format github` adds ", static mode" to each annotation's
title, and `--format sarif` sets `"mode": "static"` in the run's properties.
Rule codes are the same in both modes. A [baseline](#adopt-it-in-an-existing-repository)
records its mode too.

In pre-commit, use the [`dagwick-static`](#pre-commit) hook. In GitHub
Actions, a job needs only Python and Dagwick:

```yaml
      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"
      - run: pip install dagwick
      - name: Every DAG grades C or better (static mode)
        run: dagwick check --static dags/ --min-grade C --format github
```

## Understand a check

```bash
dagwick explain               # list every check
dagwick explain retries       # why it matters, bad and good code, how to fix it
```

The same explanations are in the [check reference](checks.md#check-reference).

## Fix

```bash
dagwick fix dags/                           # show the diff; exit 1 if there is something to fix
dagwick fix dags/ --write                   # change the files
dagwick fix dags/ --write --unsafe-fixes    # also fixes that change what the DAG does
```

| Check | Fix | Kind |
| --- | --- | --- |
| Uses current Airflow imports | Moves each deprecated import to the path Airflow points to | safe |
| Tasks retry on failure | Adds `"retries": 2` to `default_args` | unsafe |

- **Safe** fixes don't change what the DAG does.
- **Unsafe** fixes do, so they need `--unsafe-fixes` and a review. Retrying is
  only right for tasks that are idempotent (running twice gives the same
  result).

`dagwick fix` never imports or runs your files. It keeps formatting, comments
and line endings, and running it twice changes nothing. When it isn't sure,
for example an import with a comment inside it, it leaves the code alone and
`dagwick check` keeps reporting the problem. Run your formatter afterwards if
you sort imports.

In a folder, `dagwick fix` skips hidden folders, virtualenvs (any folder with a
`pyvenv.cfg`), and `venv`, `env`, `site-packages`, `node_modules`, `build` and
`dist`, so it never rewrites installed packages. A file you name on the command
line is always fixed.

## Break a check on purpose

Some DAGs break a check for a good reason: an ingest that must backfill, a task
that must never retry. Say so in the DAG file, with the reason:

```python
DAG(
    "daily_ingest",
    catchup=True,  # dagwick: ack catchup -- backfills daily files after outages
)
```

The check then shows as acknowledged and leaves the score, and `dagwick fix`
leaves it alone. Only some checks can be acknowledged; `dagwick explain <check>`
says whether one can and when it is fine. See
[Acknowledge a check on purpose](checks.md#acknowledge-a-check-on-purpose).

To review the acks, `--only-acks` lists only the acknowledged checks and the
expired acks, with their reason, end date and comment line:

```bash
dagwick check dags/ --only-acks                 # text
dagwick check dags/ --only-acks --format sarif  # an ack is a suppressed result
```

It works with every `--format`, can't be combined with a baseline, and doesn't
change the score or the exit code.

## Exit codes

| Code | `dagwick check` | `dagwick fix` | `dagwick explain` |
| --- | --- | --- | --- |
| `0` | All DAGs at or above `--min-grade`, and no new problem with `--baseline` (with any `--format`) | Nothing to fix, or `--write` fixed it | Explained |
| `1` | A DAG is below `--min-grade`, or a problem is not in the `--baseline` | There is something to fix (without `--write`) | |
| `2` | A file failed to load, the baseline can't be read or written or is from the other mode (static or full), or Airflow 3.1+ isn't installed (without `--static`) | A file couldn't be read or parsed | Unknown check |

## pre-commit

```yaml
- repo: https://github.com/dagwick/dagwick
  rev: v0.5.2
  hooks:
    - id: dagwick-fix   # apply safe fixes; the commit stops so you can review them
    - id: dagwick       # grade the changed DAG files
      args: [--min-grade, C]   # default: D
```

The `dagwick` and `dagwick-fix` hooks use `language: system`, so run
pre-commit from an environment where Airflow and Dagwick are installed.
`dagwick-fix` needs Dagwick 0.4.0 or newer. In a repository with a
[baseline](#adopt-it-in-an-existing-repository), give the `dagwick` hook
`args: [--baseline, dagwick-baseline.json]` instead.

Without Airflow (on Airflow 2, or to keep pre-commit fast), use the
`dagwick-static` hook instead of `dagwick`. It runs
`dagwick check --static` with `language: python`, so pre-commit installs
Dagwick itself and needs nothing else. It needs Dagwick 0.5.0 or newer:

```yaml
- repo: https://github.com/dagwick/dagwick
  rev: v0.5.2
  hooks:
    - id: dagwick-static   # grade the changed DAG files from their source
      args: [--min-grade, C]   # default: D
```

## GitHub Actions

```yaml
name: DAGs
on: pull_request

jobs:
  dagwick:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"
      - name: Install Airflow, your DAGs' dependencies and Dagwick
        run: |
          AIRFLOW_VERSION=3.1.8
          pip install "apache-airflow==${AIRFLOW_VERSION}" dagwick \
            -c "https://raw.githubusercontent.com/apache/airflow/constraints-${AIRFLOW_VERSION}/constraints-3.12.txt"
          pip install -r requirements.txt
      - name: Nothing left that dagwick fix can fix
        run: dagwick fix dags/
      - name: Every DAG grades C or better
        run: dagwick check dags/ --min-grade C --format github
```

Use the Airflow version you deploy, and pin actions to a commit SHA if your
organization requires it.

### Findings on the pull request

`--format github` prints each problem as a GitHub Actions annotation, so it
shows on the right line of the changed file in the pull request's diff and in
the run summary. It needs no setup: use it in the step that runs
`dagwick check`, as above.

```bash
dagwick check dags/ --format github
```

Failed checks are errors and warnings are warnings; a file that fails to load
is an error. Problems point at the same line as `dagwick check` would, and
`# noqa` comments silence them. The exit code still follows `--min-grade`, so
the step fails the same way as without `--format`.

### Findings in code scanning

`--format sarif` prints a [SARIF 2.1.0](https://docs.oasis-open.org/sarif/sarif/v2.1.0/sarif-v2.1.0.html)
log. Uploaded with `github/codeql-action/upload-sarif`, the problems show
under **Security → Code scanning** next to CodeQL, stay open until they are
fixed, and appear on pull requests too.

```bash
dagwick check dags/ --format sarif > dagwick.sarif
```

Add a job like this to the workflow above (same install step):

```yaml
  dagwick-code-scanning:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      security-events: write   # upload-sarif needs it
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"
      # ... install Airflow, your DAGs' dependencies and Dagwick as above ...
      - name: Grade the DAGs as SARIF
        run: dagwick check dags/ --format sarif > dagwick.sarif
        continue-on-error: true   # upload the findings even when a DAG fails to load
      - uses: github/codeql-action/upload-sarif@v4
        with:
          sarif_file: dagwick.sarif
          category: dagwick
```

Code scanning is free for public repositories; private ones need GitHub
Advanced Security. Each rule code (`DW101`, ...) is a rule, linked to its
entry in the [check reference](checks.md#check-reference). Run
`dagwick check` from the repository root so the paths in the log match the
repository.

## Adopt it in an existing repository

A repository with many DAGs rarely passes on the first run. Record the
problems it has today in a baseline, and fail only on new ones:

```bash
dagwick fix dags/ --write                                   # apply the safe fixes first
dagwick check dags/ --write-baseline dagwick-baseline.json  # record what is left
dagwick check dags/ --baseline dagwick-baseline.json        # from now on, only new problems
```

Commit the safe fixes, then `dagwick-baseline.json`. With `--baseline`,
`dagwick check` shows only the problems that are not in the file, and exits
with 1 if there are any. It works with every `--format`.

- **Editing a file doesn't break it.** A problem is matched by its DAG, its
  check and what it is about (a task, an import, the kind of secret), never by
  line number. A problem every task has, like "no task retries", covers each
  task, so fixing some of them is never a new problem.
- **It only shrinks.** When a problem in the baseline is fixed, `dagwick check
  --baseline` lists it as one that can be removed. To update the file, run the
  same command with `--write-baseline` instead. It rewrites the problems of the
  DAGs it checks and keeps the rest, so a run on one file changes only that
  file's DAGs.
- **It is easy to review.** The file is sorted JSON with one problem per line.
  A line added to it is a problem someone chose to keep, and it shows in the
  pull request.

In the [GitHub Actions](#github-actions) workflow, the last step becomes:

```yaml
      - name: No new problems
        run: dagwick check dags/ --baseline dagwick-baseline.json --format github
```

New problems are annotated on the pull request, and fixed ones are listed in a
notice in the run summary. In [pre-commit](#pre-commit), give the `dagwick`
hook the baseline instead of a grade:

```yaml
    - id: dagwick
      args: [--baseline, dagwick-baseline.json]
```

pre-commit passes only the changed files, so only their DAGs are compared.
`--baseline` needs Dagwick 0.4.0 or newer.

The baseline records whether it was written by a full run or by
`dagwick check --static` (`"mode"` in the file). A static run skips the checks
the source can't answer, so it can't use a full baseline, or the other way
round: every skipped problem would look fixed. `--baseline` and
`--write-baseline` with a baseline of the other mode exit with status 2 and say
so. Keep one baseline per mode, for example `dagwick-baseline.json` for CI and
`dagwick-static-baseline.json` for the `dagwick-static` hook.

Then work through the baseline:

1. Look at the most common problems in it. The fleet page in Airflow shows
   the same, across all DAGs.
2. Acknowledge the checks that are broken on purpose, with a reason, instead
   of keeping them in the baseline.
3. If a check doesn't fit your team, turn it off or change its weight in
   [`[dagwick]` settings](checks.md#tune-the-scoring). `dagwick check` reads
   the same `airflow.cfg` as the UI.

Without a baseline, start CI at `--min-grade F` or `D`, so only the worst DAGs
fail, and raise it as the DAGs improve. Both work together: with `--baseline`
and `--min-grade`, a new problem or a DAG below the grade fails the run.

## Dagwick and Ruff

Ruff has Airflow rules too (`AIR`). They are fast, need no Airflow and run in
your editor. Use both: Ruff for instant feedback while typing, Dagwick for
checks that need the real DAG, a grade, and the view inside Airflow.

| Topic | Ruff | Dagwick |
| --- | --- | --- |
| Removed or moved Airflow imports | `AIR301`, `AIR302`, `AIR311`, `AIR312`, `AIR321` | `current_imports`, fixed by `dagwick fix` |
| Explicit `schedule` | `AIR002` (the argument is missing) | `schedule` (the DAG never runs on its own) |
| `Variable.get` outside a task | `AIR003` (preview) | `parse_time_variables` |
| Values that change on every parse | `AIR304` (preview): a call like `datetime.now()` written in a DAG or task argument | `dynamic_start_date`, for `start_date`: also through variables and `default_args`, and helpers like `days_ago()` or `timezone.utcnow()` |
| Task variable named after its `task_id` | `AIR001` | — |

Dagwick's other checks look at the DAG as Airflow sees it, after
`default_args`, defaults and DAG factories: retries, timeouts,
`depends_on_past`, failure alerts, deadline alerts, owner, docs, tags, catchup,
parallel runs, auto-pause, naming, file names, tasks with no dependencies, parse
time, sensors (with run history) and secrets. Ruff doesn't check those; static
mode checks the ones the file shows.

Where both report the same problem, fixing it once clears both.

### On Airflow 2, or before you upgrade

Without Airflow 3, run Ruff's `AIR` rules and
[`dagwick check --static`](#static-mode-airflow-2-or-no-airflow) side by side.
Neither imports your DAGs or needs Airflow, so both fit in pre-commit and in a
CI job that installs only Python. They split the work:

| On Airflow 2 | Use |
| --- | --- |
| Imports and arguments that move or go away in Airflow 3 (`AIR301`, `AIR302`, `AIR311`, `AIR312`, `AIR321`) | Ruff |
| Retries, timeouts, failure and retry alerts, ownership, docs and tags | `dagwick check --static` |
| Secrets in the DAG file, `Variable.get` at parse time, a moving `start_date` | `dagwick check --static` |
| A grade per DAG, `--min-grade` and a baseline to adopt it gradually | `dagwick check --static` |

Static mode skips `current_imports`: Ruff's rules already cover the Airflow 2
→ 3 import moves, and work without Airflow 3 installed. After the upgrade,
switch to `dagwick check` (without `--static`) for every check, and write a new
baseline: a static baseline doesn't compare with a full run.

Airflow 3.2 and later also look for values that change on every parse when
they parse a DAG file, and show a DAG warning in the UI
(`[dag_processor] dag_version_inflation_check_level`: `warning` by default,
`error` to stop such a DAG from loading). Dagwick finds a moving `start_date`
before the DAG is deployed, and on Airflow 3.1 too.
