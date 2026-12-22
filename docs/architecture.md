# Architecture

Dagwick is an Apache Airflow 3 plugin. It has no server, database or process of
its own: it runs inside Airflow's api-server and reads what Airflow already
stores. It also ships an optional `dagwick check` command for CI.

```mermaid
flowchart LR
  subgraph Browser
    UI["Dagwick UI bundle<br/>(React, from Airflow)"]
  end
  subgraph api["Airflow api-server"]
    AUTH["Airflow auth manager"]
    API["Dagwick FastAPI app<br/>/dagwick/api/*"]
    MW["Theme middleware<br/>(GET /ui/config only)"]
    CORE["core: check registry,<br/>scoring, grades"]
    CHECKS["Built-in checks<br/>+ check packs"]
  end
  DB[("Airflow metadata DB<br/>serialized DAGs, DAG code,<br/>versions, runs")]
  CFG["airflow.cfg [dagwick]"]

  UI -- "same-origin fetch" --> API
  API -- "requires_access_dag /<br/>get_authorized_dag_ids" --> AUTH
  API -- "read only" --> DB
  API --> CORE --> CHECKS
  CFG --> CORE
  MW -. "adds the seasonal theme" .-> UI
```

## Parts

| Part | Where | What it does |
| --- | --- | --- |
| Plugin registration | `src/dagwick/plugin.py` | An `AirflowPlugin` that mounts the FastAPI app at `/dagwick`, adds the theme middleware, and registers two React apps: a **Dagwick tab** on every DAG and a **fleet page** in the sidebar. |
| HTTP API | `src/dagwick/api.py` | `score`, `history`, `health`, `reliability` and `fleet` endpoints, plus `config`, `checks` and `themes`. Every data endpoint is guarded by Airflow's own security dependencies. Static files come from a fixed allowlist. |
| Scoring engine | `src/dagwick/core.py` | The `@check` decorator and registry, running each check on a serialized DAG, acknowledgements, points and grades. |
| Checks | `src/dagwick/checks/` | One module per category: reliability, observability, ownership, scheduling, structure, performance, security. Check packs add more through the `dagwick.checks` entry point. |
| Acknowledgements | `src/dagwick/acknowledge.py` | Reads `# dagwick: ack` comments from DAG source with `tokenize`, never by executing it. |
| History and health | `src/dagwick/history.py`, `health.py` | Score past DAG versions, and summarise recent runs and task retries, with read-only SQLAlchemy queries. |
| Run reliability | `src/dagwick/reliability.py`, `ui/src/reliability/` | The Run reliability panel on the DAG tab: the reliability level, the summary strip, the critical path of a typical run, time lost to retries and waiting on it, and retry outcomes. Pure functions over plain records of runs, task tries and the task graph; `fetch_reliability` reads them and `summarise_reliability` builds the `GET /dagwick/api/reliability?dag_id=…` response. `fleet_reliability` gives every DAG's level and time lost to the fleet page. Not part of the score. See [reliability.md](reliability.md). |
| Settings | `src/dagwick/settings.py` | Optional, non-secret `[dagwick]` settings: `seasonal_moods`, `disabled_checks`, `weights`, `grades`, `reliability`, `reliability_cache_seconds`. |
| Themes | `src/dagwick/themes.py`, `snow.py`, `halloween.py` | Seasonal themes for the whole Airflow UI, added to Airflow's `/ui/config` reply by a middleware. |
| UI | `ui/src/` → `src/dagwick/static/dagwick.js` | React and TypeScript, built with Vite into one bundle that uses the React Airflow already provides. |
| CLI | `src/dagwick/cli.py` | `dagwick check <paths>`: loads DAG files with Airflow's `DagBag`, serializes them, and scores them with the same engine. |

## How a DAG is scored

1. The browser asks `GET /dagwick/api/score?dag_id=…`.
2. Airflow's security dependencies check that the user may read this DAG (and
   its code and task instances). If not, Airflow refuses the request.
3. Dagwick loads the **serialized** DAG from the metadata database, the DAG's
   source text (for source-based checks such as secrets and acknowledgements)
   and parse statistics.
4. `core.score_dag` runs every enabled check. Each returns a `Finding`
   (pass, warn, fail or skip). Acknowledged checks are excluded from the score.
5. Points are added up and turned into a grade with the configured thresholds.
6. The JSON report goes back to the UI, which renders it.

The fleet page does the same for every DAG the user may read, using
`get_authorized_dag_ids` to narrow the list first. What doesn't change from one
DAG to the next is read once for the whole page: each DAG's latest version hash,
the sensor history of every DAG with sensors, the settings, and each source file
(the DAGs of one file share its text and everything worked out from it). Scores
are cached per version, so a DAG is loaded and scored again only when its code,
its file or the facts its checks use change. A schedule's interval is measured
once per schedule per hour.

## How run reliability is read

Run reliability reads only what Airflow records about runs, never DAG code, in a
fixed number of read-only queries:

- **The DAG tab** (`GET /dagwick/api/reliability?dag_id=…`, needs DAG Runs and Task
  Instances): at most **four** queries. The finished runs of the last 30 days (at
  most 500) with their task counts, every try of the newest 60 of them (current
  rows, then earlier tries from `task_instance_history` on Airflow 3.1 to 3.3), and
  the serialized DAG of each version those runs used, for its task graph and
  schedule. `summarise_reliability` then works out every section in Python, with no
  database.
- **The fleet page** (`GET /dagwick/api/fleet`): at most **five** queries for all the
  DAGs together, never one per DAG: run counts per DAG, their task counts (only for
  DAGs whose level depends on the retry rate), the newest 10 runs of each DAG, their
  tries, and their earlier tries (3.1 to 3.3). The tries are looked up 500 runs at a
  time, so a fleet with more than 500 such runs takes one or two more per batch.
  The task graph and schedule come from the serialized DAG the fleet has already
  loaded to score each DAG, cached per version, so no DAG is loaded twice.
  When the reliability read fails, the fleet is returned without it and the error
  is logged. The page itself asks for the scores first (`?reliability=false`), then
  for `GET /dagwick/api/fleet/reliability`, which first loads the task graph and
  schedule of any DAG this worker hasn't scored. The task counts are kept per DAG
  and day in each worker. After `reliability_cache_seconds` one more query on
  `dag_run` finds the days whose runs changed, and only those are counted again.
  Requests that arrive together count once.

[reliability.md](reliability.md) has what each number means and how it is worked
out.

## The CLI path is different

`dagwick check` runs outside Airflow, on a developer's machine or in CI. It
**imports the DAG files** with `DagBag`, so their top-level code runs, exactly
as Airflow's own DAG processor would. Run it only on DAG files you trust. After
loading, it uses the same serialization and scoring as the plugin.

## Design rules

- No runtime dependencies: Dagwick uses the Airflow and FastAPI already
  installed.
- Read-only: no writes to the database, no DAG execution inside Airflow, no
  network calls.
- Every endpoint reuses Airflow's security; none is unauthenticated except the
  allowlisted static files the UI needs.
- Errors return a generic message and a reference id; details go to the log.

See [assurance-case.md](assurance-case.md) for why these rules make Dagwick
safe to install, and [SECURITY.md](../SECURITY.md) for how to report a problem.
