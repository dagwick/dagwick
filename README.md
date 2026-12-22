# Dagwick

[![PyPI](https://img.shields.io/pypi/v/dagwick?color=a99aff)](https://pypi.org/project/dagwick/) ![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776ab?logo=python&logoColor=white) [![CI](https://github.com/dagwick/dagwick/actions/workflows/ci.yml/badge.svg)](https://github.com/dagwick/dagwick/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-2f9e6e)](https://github.com/dagwick/dagwick/blob/main/LICENSE) [![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/dagwick/dagwick/badge)](https://scorecard.dev/viewer/?uri=github.com/dagwick/dagwick) [![OpenSSF Best Practices](https://www.bestpractices.dev/projects/16521/badge)](https://www.bestpractices.dev/projects/16521)

**Lint and fix your Airflow DAGs.** Dagwick checks DAGs for reliability and
readability (retries, timeouts, alerts, owners, docs, slow parsing, secrets in
code, deprecated imports, ...), fixes what it safely can, and explains every
check. Run it on your DAG files in CI, and see the grades inside Airflow.

```bash
pip install dagwick
dagwick check dags/ --min-grade C   # grade every DAG from A to F
dagwick fix dags/ --write           # fix what can be fixed safely
```

New to Dagwick? [Your Airflow DAG passed code review. It will still break at 3am](https://medium.com/@sakoranj2001/your-airflow-dag-passed-code-review-it-will-still-break-at-3am-9923287077b7)
is a short tour of what it checks and why.

![Dagwick: grade your Airflow DAGs from A to F, right inside the Airflow UI](https://raw.githubusercontent.com/dagwick/dagwick/main/docs/banner.png)

![Dagwick in 15 seconds: a DAG's Dagwick tab with its score, run health and score history, then the fleet page filtered by a common issue](https://raw.githubusercontent.com/dagwick/dagwick/main/docs/demo.gif)

## Try it in one command

Needs Docker. This starts a throwaway Airflow 3 with Dagwick and a few demo DAGs:

```bash
git clone https://github.com/dagwick/dagwick && docker compose -f dagwick/demo/compose.yaml up
```

Open <http://localhost:8080> and click **Dagwick** in the sidebar. No login:
the sandbox is reachable only from your machine. Stop it with `Ctrl+C`. See
[`demo/`](demo/) for grading the demo DAGs from the command line instead.

## Setup

**1. Install** it where Airflow runs:

```bash
pip install dagwick
```

Using Docker? Add `dagwick` to your Airflow image's `requirements.txt`.

**2. Restart** the Airflow api-server.

**3. Open Airflow.** You now have:

- a **Dagwick** tab on every DAG page, and
- a **Dagwick** page in the sidebar that grades all your DAGs.

That's it. There is nothing to configure.

## Your team, your rules

The checks are defaults, not laws. What a good DAG looks like depends on your
team, so every check can be retuned:

- **Change how much a check counts:** `weights` under `[dagwick]` in
  `airflow.cfg`, e.g. `weights = retries:20, tags:2`.
- **Turn a check off for the whole deployment:** `disabled_checks`, e.g.
  `disabled_checks = file_name, naming`.
- **Accept a check for one DAG, with a reason:**
  `# dagwick: ack <check> -- <reason>` in the DAG file.

See [tune the scoring](https://github.com/dagwick/dagwick/blob/main/docs/checks.md#tune-the-scoring)
and [acknowledge a check on purpose](https://github.com/dagwick/dagwick/blob/main/docs/checks.md#acknowledge-a-check-on-purpose).

Defaults you already set elsewhere count too. Dagwick reads the DAG as Airflow
loaded it, so `default_args` from a shared module and `airflow.cfg` defaults
such as `default_task_retries` and `default_task_execution_timeout` are seen
like values written in the DAG file.

## What you get

- **A score and a grade for every DAG.** 24 checks in 7 categories:
  reliability, observability, ownership, scheduling, structure, performance
  and security. Each check that doesn't pass tells you how to fix it. See
  [what it checks](https://github.com/dagwick/dagwick/blob/main/docs/checks.md).
- **Checks that read your DAG file without running it:** `Variable.get` at
  parse time, deprecated Airflow imports, hard-coded secrets (the value is
  never shown), a `start_date` that moves on every parse, and sensors that
  hold a worker slot while they wait.
- **Run reliability** next to the score: can you rely on this DAG
  (Reliable, At risk or Unreliable, and why), its success and retry rates over
  the last 30 days, the time its runs lose to retries and waiting, the critical
  path of a typical run, and which retried tasks are flaky and which are
  failing. The fleet page shows every DAG's level and time lost. It never
  changes the score. See
  [Run reliability](https://github.com/dagwick/dagwick/blob/main/docs/reliability.md).
- **Score history:** the score of each of the last 20 versions of a DAG, and
  which checks started or stopped passing at each step.
- **A fleet page** that grades all the DAGs you can see and shows the most
  common issues. **Download CSV** saves the DAGs shown (dag_id, owners, tags,
  score, grade, failing, warning and acknowledged checks, expired acks, runs and success
  rate over 30 days, reliability level and time lost). The file is built in your browser from what you are allowed to see.
  To put the same data in a dashboard, see
  [Fleet data in a dashboard](https://github.com/dagwick/dagwick/blob/main/docs/dashboards.md).
- **`dagwick check`, `dagwick fix` and pre-commit hooks** to lint and fix DAG
  files before they are merged. See [Lint and fix DAG files](#lint-and-fix-dag-files).
- **Break a check on purpose, with a reason.** Some DAGs need `catchup=True`
  or no retries. See [Acknowledge a check on purpose](#acknowledge-a-check-on-purpose).
- **Your own rules as a check pack:** a separate package that adds checks
  through an entry point. See
  [Write a check pack](https://github.com/dagwick/dagwick/blob/main/docs/checks.md#write-a-check-pack).

Wick, the little flame, dresses up for holidays like Newroz, Eid, Çarşema Sor,
Diwali, Christmas and Halloween ([seasonal moods](https://github.com/dagwick/dagwick/blob/main/docs/moods.md)).

![The Dagwick tab on a DAG](https://raw.githubusercontent.com/dagwick/dagwick/main/docs/screenshots/dag-tab.png)

![The Dagwick fleet page](https://raw.githubusercontent.com/dagwick/dagwick/main/docs/screenshots/fleet.png)

## Acknowledge a check on purpose

Some DAGs break a check for a good reason: an ingest DAG uses `catchup=True` to
backfill the days it missed during an outage, or a task that inserts without
de-duplicating must never retry. Tell Dagwick with a comment in the DAG file:

```python
# dagwick: ack <check> -- <reason>
```

For example:

```python
DAG(
    "daily_ingest",
    catchup=True,  # dagwick: ack catchup -- backfills one file per missed day
    default_args={"retries": 0},  # dagwick: ack retries -- inserts are not idempotent
)
```

After Airflow parses the file again, the check is shown greyed out with your
reason, and it no longer counts toward the score. It is never hidden, and the
fleet page counts it as "acknowledged". To score the check again, delete the
comment.

- Put the comment anywhere in the file. It applies to every DAG in that file.
- One comment can name several checks: `# dagwick: ack retries, catchup -- <reason>`.
- The reason after `--` is required. Without it the comment is ignored.
- To stop an ack from becoming permanent, end the reason with a date:
  `# dagwick: ack retries -- waiting on idempotent loader, until 2027-03-01`.
  The ack counts through that day. After it, the check counts toward the score
  again, the DAG tab and `dagwick check` say "ack expired on 2027-03-01", and
  the fleet page and its CSV count the expired acks. Fix the check, or move the
  date if the reason still holds. Without a date, the ack never expires.
- The date must be written `YYYY-MM-DD`. A date Dagwick can't read is shown as
  a warning on the check, and that ack has no end date until you correct it.
- Dagwick reads the comment from the DAG's source code; it never runs the file.

**Review your acks**, so they don't turn into permanent debt:

- On the fleet page, click the **acknowledged** or **acks expired** figure to
  list only the DAGs with an ack, or with an expired one. The filter shows as a
  chip next to grade, issue and search, and **Download CSV** saves only those
  DAGs (with an `acknowledged_checks` column next to `expired_acks`).
- On the DAG tab, the **Acknowledged** tab, next to Needs attention, All checks
  and Passed, lists the acknowledged checks with their reason and end date, and
  the expired acks.
- `dagwick check dags/ --only-acks` lists only the acknowledged checks and
  expired acks, with their reason, end date and the line of the comment, in
  every `--format` (text, `json`, `github` and `sarif`, where an ack is a
  suppressed result). It doesn't change the score or the exit status.
- The API takes an optional `status` filter: `/dagwick/api/score?dag_id=…&status=ack,ack_expired`
  keeps only those checks (the score and counts stay the DAG's own), and
  `/dagwick/api/fleet?status=ack` only the DAGs with such a check. The statuses
  are `pass`, `warn`, `fail`, `skip`, `ack` and `ack_expired`.

**Checks you can acknowledge** (use the id in the comment):

| Check | Id | The reason must say |
| --- | --- | --- |
| Tasks retry on failure | `retries` | why the DAG breaks it on purpose |
| Fixed start_date | `dynamic_start_date` | why the DAG breaks it on purpose |
| Retries are visible | `retry_alerts` | why the DAG breaks it on purpose |
| Has a schedule | `schedule` | why the DAG breaks it on purpose |
| No surprise backfills | `catchup` | why the DAG breaks it on purpose |
| Bounded parallel runs | `max_active_runs` | why the DAG breaks it on purpose |
| Safe use of depends_on_past | `depends_on_past` | why the DAG breaks it on purpose |
| Split into steps | `decomposition` | why the DAG breaks it on purpose |
| Tasks are connected | `isolated_tasks` | why the DAG breaks it on purpose |
| Someone hears about failures | `failure_alerts` | where failures are alerted instead, e.g. a central listener or a Grafana rule |
| Someone hears about late runs | `deadline_alerts` | how a late run is noticed instead, e.g. a freshness check on the data |
| Stops after repeated failures | `auto_pause` | what stops the DAG when it keeps failing, e.g. on-call pausing it by hand |
| Sensors free their worker slot | `sensor_slots` | why the sensor must keep its worker slot, e.g. it needs sub-minute reaction |

Every other check (owner, docs, tags, timeouts, naming, file name, imports,
parse time, `Variable.get` and secrets) **can't be acknowledged**: each one
protects something every DAG needs. A comment for one of them is ignored, and
the Dagwick tab says so. Run `./dev/run.sh` from a clone of this repository to
see a demo DAG (`demo_acknowledged_ingest`) with every case.

## Lint and fix DAG files

The same checks run on your DAG files, before they are merged:

```bash
dagwick check dags/ --min-grade C   # grade every DAG; exit 1 if any is below C
dagwick fix dags/ --write           # fix what can be fixed safely
dagwick explain retries             # why a check exists, with bad and good code
```

- `dagwick check` needs Airflow 3.1+ installed next to it, and it **imports the
  DAG files**, so their top-level code runs, as in Airflow's DAG processor.
  The Airflow plugin itself never runs DAG code.
- `dagwick fix` never imports or runs the files. It moves deprecated imports
  to their new path, and with `--unsafe-fixes` adds missing retries. Without
  `--write` it only shows the diff.
- `dagwick explain` needs neither Airflow nor your DAGs.
- In a repository with many DAGs, `dagwick check dags/ --write-baseline
  dagwick-baseline.json` records today's problems, and `--baseline
  dagwick-baseline.json` then fails only on new ones.

pre-commit:

```yaml
- repo: https://github.com/dagwick/dagwick
  rev: v0.5.2
  hooks:
    - id: dagwick-fix
    - id: dagwick
      args: [--min-grade, C]   # default: D
```

The `dagwick` and `dagwick-fix` hooks use `language: system`, so run
pre-commit where Airflow and Dagwick are installed.

### On Airflow 2, or no Airflow in CI?

Use static mode. It reads the DAG files without importing them or Airflow, so
it needs nothing but Dagwick and works the same on Airflow 2:

```bash
pip install dagwick
dagwick check --static dags/ --min-grade C
```

It runs the checks the file can answer (secrets, retries, timeouts, alerts,
owner, docs, tags, ...) and skips, never fails, what it can't see, like a
value imported from another module. Each grade says how many checks ran:
`A  95.0  my_dag  (dags/my_dag.py)  static, 17 of 24 checks`. In pre-commit,
use the `dagwick-static` hook: pre-commit installs Dagwick for it.

```yaml
- repo: https://github.com/dagwick/dagwick
  rev: v0.5.2
  hooks:
    - id: dagwick-static
      args: [--min-grade, C]   # default: D
```

Without `--static`, `dagwick check` on Airflow 2 exits with status 2 and
suggests it. [What static mode can and can't see](https://github.com/dagwick/dagwick/blob/main/docs/linting.md#static-mode-airflow-2-or-no-airflow).

**[Lint and fix your DAGs](https://github.com/dagwick/dagwick/blob/main/docs/linting.md)**
has everything else: exit codes, a GitHub Actions workflow, how to adopt it in
an existing repository, and how it fits next to Ruff's Airflow rules.

## Requirements

- Apache Airflow 3.1 or newer for the plugin and `dagwick check`
  (`dagwick check --static` needs no Airflow, and works on Airflow 2)
- Python 3.10 – 3.15

Dagwick has no dependencies of its own, so installing it never changes your
other packages. It is read-only and only shows each user the DAGs they can
already see.

### Permissions

Airflow only shows plugin pages to users who may read the list of plugins.
With the FAB auth manager (`apache-airflow-providers-fab`), the **Admin** and
**Op** roles can do that, but **Viewer** and **User** cannot. For them the
Dagwick tab and sidebar page are missing, and `/plugin/dagwick-fleet` shows
Airflow's "page not found". Dagwick is not broken; give the role that
permission:

```bash
airflow roles add-perms Viewer -a can_read -r Plugins
airflow roles add-perms User -a can_read -r Plugins
```

Users still only see the DAGs they may read. With another auth manager, give
the same users read access to plugins in that manager.

Dagwick also asks for the same DAG sub-permissions Airflow itself requires for
the data behind each grade. A role without them gets "Forbidden" instead of
that DAG's grade:

| Page | Needs read on the DAG, plus |
| --- | --- |
| Score on the DAG tab | DAG Code, Task Instances |
| Score history | DAG Code, DAG Versions |
| Run reliability | DAG Runs, Task Instances |
| Fleet page | DAG Code, DAG Runs, Task Instances |

Airflow's built-in roles normally include these; check any custom roles.
With the default SimpleAuthManager there is nothing to set.

## Verify a release

From 0.3.0, every release is built and signed by the release workflow in this
repository. To check that the wheel you install is the one it built:

```bash
pip download dagwick==0.3.0 --no-deps -d dagwick-download
gh attestation verify dagwick-download/*.whl -R ardalan-jalal/dagwick
```

Releases up to 0.3.x were signed before the repository moved to the
`dagwick` organization, so they verify against `ardalan-jalal/dagwick` as
above. Later releases verify with `-R dagwick/dagwick`.

The GitHub release also carries a Sigstore bundle (`.sigstore.json`) for the
wheel and the sdist. See
[Releasing](https://github.com/dagwick/dagwick/blob/main/RELEASING.md#verify-a-release)
for how to check those.

## Remove

```bash
pip uninstall dagwick
```

Then restart the api-server.

## More

- [Seasonal moods, and how to turn them off](https://github.com/dagwick/dagwick/blob/main/docs/moods.md)
- [What it checks, and how to add your own checks](https://github.com/dagwick/dagwick/blob/main/docs/checks.md)
- [Roadmap](https://github.com/dagwick/dagwick/blob/main/ROADMAP.md)
- [Security](https://github.com/dagwick/dagwick/blob/main/SECURITY.md) · [Contributing](https://github.com/dagwick/dagwick/blob/main/CONTRIBUTING.md) · [Changelog](https://github.com/dagwick/dagwick/blob/main/CHANGELOG.md) · [Releasing](https://github.com/dagwick/dagwick/blob/main/RELEASING.md)
- License: [MIT](https://github.com/dagwick/dagwick/blob/main/LICENSE)
