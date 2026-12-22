# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.2] - 2026-12-22

### Fixed

- **The fleet page no longer waits for run reliability**, which took seconds on every
  load when DAGs have many runs and tasks. Scores show first; the reliability columns
  fill in when `/api/fleet/reliability` (new) answers. `/api/fleet` still includes
  reliability unless asked not to with `reliability=false`.
- **Run reliability takes much less database work**, on the fleet page and the DAG tab.
  Retried tasks are counted once per DAG and kept for 10 minutes in each api-server
  worker (then only the days whose runs changed are counted again), and only for DAGs
  whose level depends on them; the newest runs' tries are
  looked up by run, so Postgres no longer has a reason to scan all of `task_instance`.
  The new `reliability_cache_seconds` setting under `[dagwick]` changes the 10 minutes
  (0 turns it off). Apart from retry counts up to that old, every number is unchanged.

## [0.5.1] - 2026-12-20

### Fixed

- **The fleet page loads in about a second instead of ten** with 1,000 DAGs. The
  first load after the api-server starts scored every DAG and, for each one, walked
  its cron schedule back 90 days (up to 2,000 steps) and re-read its whole file; a
  file that defines many DAGs was read once per DAG. A schedule's interval is now
  measured once per schedule, and a file once for all its DAGs. Later loads read
  each DAG's version hash and sensor history in one query for the whole fleet
  instead of one or three per DAG (about 200 ms down to 35 ms), and the page asks
  for its settings and seasonal theme while the fleet is still loading, not after.
  Rows off the screen are laid out only when scrolled to, so a big fleet is on
  screen sooner. Scores, grades and every other output are unchanged.

## [0.5.0] - 2026-12-17

### Added

- **Filter by acknowledged checks** (#206), so acks can be reviewed before they
  turn into permanent debt. On the fleet page, the **acknowledged** and **acks
  expired** figures are filters (shown as chips next to grade, issue and search,
  cleared with the owner/tag scope), and **Download CSV** honours them; the CSV
  gains an `acknowledged_checks` column. The DAG tab has an **Acknowledged** tab
  listing the acknowledged checks with their reason and end date, and the
  expired acks. `dagwick check --only-acks` lists only those, with the line of
  each `# dagwick: ack` comment, in every `--format` (in SARIF an ack is a
  suppressed result); the score and exit status don't change. `/api/score` and
  `/api/fleet` take an optional `status` filter (`pass`, `warn`, `fail`, `skip`,
  `ack`, `ack_expired`; repeat it or separate with commas). An expired ack now
  keeps its `ack_reason`, so it can be reviewed.
- **`dagwick check --static`: check DAG files without Airflow** (#194, part
  of #193). It reads the files with `ast` and never imports them or Airflow, so
  it runs on Airflow 2 and in CI jobs without Airflow. It finds `DAG(...)`,
  `with DAG(...)` and called `@dag` functions with a literal dag_id, and runs
  the five checks that read the source: `hardcoded_secrets`,
  `parse_time_variables`, `dynamic_start_date`, `file_name` and `naming`
  (literal task ids), with the same result as a loaded DAG. Every other check is
  SKIP ("Not visible in the source"), never FAIL, and the grade is over the
  checks that ran, so `--min-grade` works as before. A DAG factory whose
  dag_ids are built at parse time is listed as "no DAG found statically".
  `[dagwick]` settings come from `$AIRFLOW_HOME/airflow.cfg` or `--config`.
- **`dagwick check --static` reads literal values, so 15 more checks run**
  (#195, part of #193): `owner`, `tags`, `docs`, `schedule`, `catchup`,
  `auto_pause`, `max_active_runs`, `dagrun_timeout`, `retries`,
  `execution_timeout`, `failure_alerts`, `retry_alerts`, `depends_on_past`,
  `decomposition` and `isolated_tasks`. Values come from `DAG(...)` and
  `@dag(...)` (with the Airflow 2 names `schedule_interval` and `timetable`),
  `default_args` (of the DAG and of task groups), operator calls and
  `@task(...)`: literals, names assigned once in the file, `timedelta(...)` and
  `pendulum.duration(...)`. Dependencies come from `>>`, `<<`,
  `set_upstream` / `set_downstream`, `chain`, `chain_linear`,
  `cross_downstream` and TaskFlow results. A value from an import, a function
  call or `**kwargs`, tasks made in a loop or a condition, and a missing
  argument whose default comes from Airflow's config or differs between Airflow
  2 and 3 (`schedule`, `catchup`) are SKIP with a message that says why. A test
  checks every Airflow example DAG, demo DAG and golden fixture: the static
  result is the loaded one or SKIP.
- **Static mode says so in every output, baseline and hook** (#196, part of
  #193). The text output shows `static, 17 of 24 checks` after each static
  grade and ends the summary with `(static mode)`. `--format json` gives each
  DAG `"mode"` (`"static"` or `"full"`), `"checks_run"` and `"checks_total"`;
  `tests/schemas/check.json` describes the whole JSON output. `--format github`
  adds ", static mode" to annotation titles and `--format sarif` sets
  `"mode": "static"` in the run's properties; rule codes don't change. A
  baseline records the mode it was written in, and using it in the other mode
  exits with status 2 instead of reporting every skipped problem as fixed. A
  baseline without a mode is from a full run. The new pre-commit hook
  `dagwick-static` runs `dagwick check --static` with `language: python`, so
  pre-commit installs Dagwick and no Airflow is needed.
- **Static mode is tested where its users are, and documented** (#197, part of
  #193). CI runs the static tests, `dagwick check --static` on the demo DAGs and
  `dagwick check` without the flag (exit 2 with the hint) with no Airflow
  installed and on Airflow 2.10 and 2.11, next to the Airflow 3 matrix. A test
  runs the static path with `airflow` blocked in `sys.modules` and fails on any
  attempt to import it, even one that is caught. The README has an "On Airflow
  2, or no Airflow in CI?" section; `docs/linting.md` has a static mode section
  (what it can and can't see, which checks run, why a missing `schedule` or
  `catchup` is SKIP) and how it pairs with Ruff's `AIR` rules on Airflow 2. The
  PyPI description says the CLI works on Airflow 2 in static mode.
- **The Run reliability panel on the DAG tab** (#173, epic #165). It replaces
  Run health next to the score and answers two questions: can I rely on this
  DAG, and where do its runs lose time? From the top: the summary strip with
  the reliability level (#169), the critical path of a typical run (#170) with
  the time lost to retries and waiting on it (#168) beside duration drift
  (#171), and retry outcomes (#172). One request,
  a skeleton while it loads, one line when there are no runs, the strip alone
  before there are enough runs for the rest, and a note when the DAG is paused
  (the reliability response's `window` adds `paused`). Shape and colour
  together, never colour alone: an amber dot is a retry, a red square a
  failure, a hatch is waiting. The columns stack on narrow screens. Never part
  of the score.
- **Duration drift** (#171): is the typical run getting slower, and why? The
  median successful run of the last 7 days against the rest of the window
  (`4m 28s → 5m 20s · +19 %`), split into the tasks, retries and waiting that
  caused it, as a diverging bar chart that always adds up to the change
  (anything medians can't explain is shown as "unattributed"). Only critical-path
  time counts, so a slower task off the path contributes nothing. One takeaway
  line, "slower since 26 Nov" when one day explains the change, a green
  "Stable" line under 10 % and 30 s, and a busy DAG compares its older and newer
  runs instead of weeks. Click a task's row to highlight it in the critical path.
  The response's `drift` section is filled in (tests/schemas/reliability.json).
- **Reliability on the fleet page** (#176). Every DAG gets a **Reliability**
  column (the level as a mark and a word, its reasons in the tooltip) and a
  **Time lost (30 d)** column (retries, queue and scheduling in the tooltip).
  A Sort menu with **Least reliable** and **Most time lost**, filter chips for
  Unreliable, At risk and Reliable, and a summary line: "3 DAGs unreliable ·
  7 at risk · 1h 42m lost to retries and queues in 30 days", linking the three
  DAGs that lost the most. The level uses the DAG tab's rules on the same runs;
  time lost is estimated from each DAG's newest 10 runs. At most five
  read-only queries for the whole fleet, however many DAGs (0.25 to 0.45 s for
  300 DAGs on SQLite). The fleet API adds `reliability` to each DAG, and the
  CSV adds `reliability` and `time_lost_seconds` columns at the end. Same
  permissions as before.
- **Docs: [Run reliability](docs/reliability.md)** (#175): what every number
  means, how it is worked out, the level's rules and settings, and the limits.
- **Run reliability data and endpoint** (#167). `GET /dagwick/api/reliability?dag_id=…`
  returns the data the coming Run reliability panel (#165) is built on: the
  finished runs of the last 30 days (the newest 500 as records, with every run of
  the window counted for the summary and the level) with their task counts, every
  try of the last 60 runs (earlier tries included), and the task graph of each
  DAG version they used. Same permissions as `/health` (DAG Runs and Task
  Instances), read-only, at most four queries (eight for a DAG with more than 500
  runs in the window), and not part of the score.
  `/health` is unchanged.
- **Reliability level and the summary strip** (#169). The reliability response's
  `level` says whether a DAG can be relied on: Reliable, At risk, Unreliable, or
  Not enough runs (fewer than 10 finished runs), with machine-readable reasons
  ("1 failed run in the last 7 days"). The last run failing, a success rate
  below 90 % or stale data (last success older than two schedule intervals;
  never for DAGs without a schedule) make it Unreliable; 98 %+ success, under
  2 % retried tasks and no failure in 7 days make it Reliable. Thresholds are
  set with `[dagwick] reliability = reliable_success:98, unreliable_success:90,
  reliable_retry_rate:2, quiet_days:7, min_runs:10` (or
  `AIRFLOW__DAGWICK__RELIABILITY`); invalid values are logged and ignored. A new
  summary strip component shows the level as a three-step meter with the
  reasons in its tooltip, plus success rate, retry rate, time since the last
  failure, time lost to retries and queue (#168) and the last run. Never part
  of the score.
- **Retry outcomes** (#172, supersedes #150). The reliability response's
  `retries` section lists, per task that retried, whether its retries recovered
  it or ran out, tagged **Failing**, **Flaky** or **Occasional**, with the run
  time the retries added and a link to the newest retried try's log. It also
  counts failed runs that recovered on the next run without a code change.
  Manual clears are not counted as retries; how they are told apart, and when
  they can't be, is in [docs/retry-outcomes.md](docs/retry-outcomes.md).

- **A demo DAG for Run reliability** (#174), for contributors:
  `dev/dags/demo_reliability.py` misbehaves on purpose, with a flaky task, a
  failing one, one that slows down after 20 runs, a long task off the critical
  path, two tasks queueing on a one-slot pool (`./dev/run.sh` creates it), a
  mapped task and a task group. `DAGWICK_DEMO_SEED` makes its failures
  reproducible. `scripts/reliability_fixture.py` saves its sandbox runs as a
  golden fixture (`tests/golden/reliability_demo.json`) that the backend and UI
  tests use.

### Changed

- **`dagwick check` without `--static` needs Airflow 3.1+** (#194): when
  Airflow isn't installed or is older, it exits with status 2 and a one-line
  hint to use `--static`, instead of a traceback.
- **Run health is replaced by Run reliability on the DAG tab** (#173). Its
  failing tasks, flaky tasks, run strip and freshness line are covered by the
  reliability level, the summary strip and retry outcomes. `/dagwick/api/health`
  is unchanged and still gives the fleet page its success rates.

## [0.4.0] - 2026-12-06

> **Check your roles before upgrading.** Dagwick now asks for the same DAG
> permissions as Airflow itself: the Dagwick tab needs DAG Code and Task
> Instances, score history also needs DAG Versions, run health also needs DAG
> Runs, and the fleet page needs DAG Code, DAG Runs and Task Instances. Under the FAB
> auth manager, a custom role with only plain DAG read no longer sees
> Dagwick's tab or fleet page until those permissions are added. The default
> SimpleAuthManager is not affected. Details under *Changed* below.

### Removed

- **The config-only theme files** (`themes/`). The Christmas and Halloween
  themes are built into Dagwick (the **Themes** tab), so the separate
  `[api] theme` JSON files were a second copy to keep up to date.
- **The validation kit** (`scripts/fleet_review.py`, `docs/validation.md`),
  written for the real-deployment review in #33, which is done. For a
  one-off report use **Download CSV** on the fleet page, or the fleet API in
  [docs/dashboards.md](docs/dashboards.md).

### Added

- **The DAG tab shows where to look** (#102). Each check that needs work shows
  the line of the DAG file next to its message ("line 14"), the same place
  `dagwick check` reports. Score reports (the API and `dagwick check --json`)
  carry it as `line` on each check. Check packs can set it with the new
  optional `Finding(..., line=14)`; when they don't, Dagwick finds the line in
  the stored source with `ast`, never running it. Additive: existing packs work
  unchanged.
- **Flaky tasks: the ones that only succeed after a retry** (#150). A retried
  task ends green, so Airflow hides it. The Run health panel now lists the top
  three tasks that needed a retry to succeed in the last 30 days ("`call_api`
  needed a retry in 9 of 30 runs"), when each last did, and a link to the log
  of the try that failed. A mapped task counts once per run. A failed run whose
  next run succeeded with the same DAG version is called a flaky run, not a
  broken one: the panel counts them and the run strip marks their squares. The
  health API adds `flaky_tasks`, `flaky_tasks_total`, `flaky_runs`, and
  `flaky` on each strip run. One bounded, read-only query; no new permissions,
  and not part of the score.
- **Which tasks make a DAG fail** (#148). The Run health panel lists the top
  three tasks behind the failed runs of the last 30 days ("`load_orders`: 5 of
  6 failures"), when each last failed, and a link to the latest failed try's
  log in Airflow. It also says whether the DAG is failing right now ("Failing
  since 24 Nov, last 4 runs"). A task counts when it ended `failed` (not
  `upstream_failed`); a mapped task counts once per run. The health API adds
  `failing_tasks`, `failing_tasks_total` and `failing_streak`. One bounded,
  read-only query; no new permissions, and not part of the score.
- **Adopt Dagwick in a repository that already has problems** (#104).
  `dagwick check --write-baseline dagwick-baseline.json` records the problems
  found today, and `dagwick check --baseline dagwick-baseline.json` then shows
  and fails on only the problems that are not in it.
  - A problem is matched by its DAG, its check and what it is about (a task,
    an import, the kind of secret), never by line number, so editing a DAG
    file doesn't break the baseline.
  - Fixed problems are listed as "can be removed from the baseline", so it
    only shrinks. `--write-baseline` updates only the DAGs it checks, so it is
    safe to run on one file.
  - The file is sorted JSON with one problem per line, so changes to it are
    easy to review.
  - It works with every `--format` and with the `dagwick` pre-commit hook
    (`args: [--baseline, dagwick-baseline.json]`). A new fuzz target feeds the
    reader random files. See "Adopt it in an existing repository" in
    `docs/linting.md`.
- **Acks that expire** (#106). An ack comment can end on a date:
  `# dagwick: ack retries -- waiting on idempotent loader, until 2027-03-01`.
  After that day the check counts again, and the DAG tab and `dagwick check`
  say "ack expired on 2027-03-01". The fleet page and the API count expired
  acks (`expired_acks`), and the fleet CSV has a new `expired_acks` column
  after `warning_checks`. `dagwick fix` no longer skips a check whose ack has
  expired. Acks without a date work as before; a date that can't be read is
  shown as a warning, and that ack does not expire.
- **A Newroz theme for all of Airflow** (19–23 March), drawn behind Airflow's
  page so it never covers text or buttons. Bonfires flicker on mountains drawn
  as fine lines along the bottom, sparks and glowing embers drift up across the
  page, and a line of torches climbs the hillside to one of the fires, as at
  Akre. The Kurdish sun with its 21 rays turns slowly in the corner and sends
  soft beams of dawn light across the page, and realistic nergiz and red
  tulips sway in the bottom corners with a butterfly resting on each bunch.
  Like Christmas and Halloween it shows by itself on its dates, can be applied
  any day from the **Themes** tab, and stands still for viewers who prefer
  reduced motion.
- **A Lunar New Year theme for all of Airflow**, from New Year's Eve to the
  Lantern Festival on the 15th day (about 5–20 February 2027; the dates
  follow the Chinese calendar). A string of red palace lanterns sways along
  the top, paper sky lanterns rise from the bottom in two depths and float
  away, a shooting star crosses the sky now and then under a full moon, and
  branches of plum blossom reach in from the bottom corners. Drawn behind
  Airflow's page, it shows by itself on its dates, can be applied from the
  **Themes** tab, and stands still for viewers who prefer reduced motion.
- **Run health verdict and run strip** (#151). The run health panel now opens
  with one sentence that says what the numbers mean: *Healthy*, *Flaky*
  (fails about 1 run in N, mostly in one task, recovers on the next run, or
  tasks that keep needing a retry), *Broken since <date>* (the last runs
  failed, in which task), *Stale* (no success for two usual gaps between
  runs), *Last run failed*, *Getting slower*, or *Not enough runs*. Below it,
  a strip of the newest 90 runs in the window, oldest to newest, one square
  per run: coloured by state, taller when it failed, each a link to the run
  in Airflow with its state and failing task in the label. The tiles stay
  below as the detail. `/dagwick/api/health` returns the new `verdict`,
  `strip` and `earlier_median_seconds` fields.
- **Is the data fresh?** (#149). Run health compares the last successful run
  with the schedule ("Stale: last success 3 days ago; it runs daily") and
  counts missed runs: expected runs that never started or never finished, for
  example while the DAG was paused. It is stale after two intervals without a
  success. The interval comes from the serialized timetable (cron, timedelta
  and the common Airflow 3 timetables); DAGs that are manual, asset-triggered
  or use another timetable get a "freshness is not checked" note instead of a
  false alarm. Read-only and not part of the score; Airflow 3 has no SLAs, so
  this is the "silently stopped delivering" signal.
- **Findings on pull requests and in code scanning** (#103). `dagwick check`
  has a new `--format` option:
  - `--format github` prints GitHub Actions annotations, so problems show
    inline on the pull request with no setup.
  - `--format sarif` prints SARIF 2.1.0 for `github/codeql-action/upload-sarif`,
    so problems show under Security → Code scanning, one rule per rule code.
  - Both point at the file, line and column, and respect `# noqa`.
  - A SARIF result's fingerprint is made of what the problem is about, never
    the line of code, so a secret in a DAG file stays out of the log.
  - `--format json` is the same as `--json`, which stays.
  - No new dependency. `docs/linting.md` has a workflow for each.
- **New Year no longer looks like Dagwick's birthday.** On its dates the
  banner's Wick wears a black top hat with a gold band instead of a party hat,
  a gold clock at midnight stands next to the candle, the sign is 🥂, and gold
  stars and fireworks replace the confetti.
- **Dispute a check.** A failing or warning built-in check in the Dagwick tab
  now links to a "Dispute a check" GitHub issue form, pre-filled with the
  check id only (never the DAG id, file or code; the link sends no referrer).
  `dagwick check` prints the same link to stderr when a check is flagged; JSON
  output is unchanged. Checks from check packs get no link.
  The form replaces the "False alarm" form: pick "False alarm" in it instead.
- **Every check explains itself** (#107). Each built-in check now says why it
  matters, with bad and good code, how to fix it and when it's fine to
  acknowledge it:
  - `dagwick explain` lists every check, and `dagwick explain <check>`
    explains one. It works without Airflow installed.
  - The new "Check reference" in `docs/checks.md` has the same text. It is
    generated from the checks, so the docs and the CLI can't disagree.
  - In the Dagwick tab, a check that needs work shows **Why it matters** above
    **How to fix**, and links to its section of the reference.
  - `/api/checks` and score reports include `why`.
  - Check packs can explain their checks too, with the new optional `why`,
    `bad` and `ack_when` parameters of `@check`.
- **`dagwick fix`** (#105) repairs DAG files automatically. It shows a diff
  (and exits 1 if there is something to fix); `--write` changes the files.
  - Safe fix: deprecated Airflow imports move to the path Airflow points to.
    An import that mixes moved and current names is split.
  - Unsafe fix, only with `--unsafe-fixes`: missing retries get
    `"retries": 2` in `default_args`. It is left out when the file already
    sets retries anywhere, even `retries=0`.
  - It never imports or runs the files, keeps formatting, comments and line
    endings, skips checks the file acknowledges, and is idempotent. A new fuzz
    target checks that a fix always leaves valid Python.
  - In a folder it skips virtualenvs, `site-packages`, `node_modules`, `build`
    and `dist`, so it never rewrites installed packages.
  - `dagwick check` marks fixable problems with `[dagwick fix]`.
- **`dagwick-fix` pre-commit hook.** It applies the safe fixes to changed DAG
  files; pre-commit then stops the commit so you can review them.
- New check, **Fixed start_date** (`dynamic_start_date`, #108): fails when a
  `start_date` reads the clock (`datetime.now()`, `pendulum.today()`,
  `timezone.utcnow()`, a `days_ago()` helper, ...), so it moves forward every
  time the file is parsed: runs may never become due, and in Airflow 3 each new
  value makes a new DAG version. The serialized DAG only keeps the timestamp,
  so the check reads the DAG file: `start_date` on the DAG, `@dag`, a task or
  in `default_args` (inline, through a variable, `dict()`, `{**base}`,
  `default_args["start_date"] = ...`), directly or through variables, also
  inside DAG factories. Code inside tasks runs when the task runs and is left
  alone. Each finding names the line. Reliability, 10 points; it can be
  acknowledged. Compared with Ruff's `AIR304` in `docs/linting.md`.
- **Lint and fix your DAGs** (`docs/linting.md`, #113): install, check, fix,
  explain, acknowledging checks, exit codes, pre-commit, a GitHub Actions
  workflow, adopting Dagwick in an existing repository, and how it fits next
  to Ruff's Airflow rules. A test checks every `dagwick` command and hook the
  docs show.
- New check, **Tasks are connected** (`isolated_tasks`, #111): warns when a
  task has no upstream and no downstream task while most of the DAG's tasks
  are connected. That is usually a forgotten `>>`: the task runs as soon as
  the DAG run begins, in parallel with everything else. The affected tasks are
  listed. DAGs whose tasks are all or mostly independent on purpose (a batch
  of separate jobs) are skipped. It reads the serialized DAG, so dependencies
  set through task groups, `chain()` or a task's input, including mapped
  tasks, count. Structure, 3 points; it can be acknowledged.
- New check, **Safe use of depends_on_past** (`depends_on_past`, #109). Tried
  on a real Airflow 3 scheduler: after one failure, the later runs of a task
  with `depends_on_past` stay "running" with no error, because Airflow's
  deadlock check skips them. The check fails when `depends_on_past` meets
  `catchup=True` and more than one active run (every missed interval is stuck
  at once), and warns when `default_args` sets it for every task. With
  `max_active_runs=1` a failure holds up one run, which is how
  `depends_on_past` is meant to work. Read per task from the serialized DAG
  (`wait_for_downstream` counts too); the line comes from the DAG file. DAGs
  without it are skipped. Reliability, 8 points; it can be acknowledged.
- New check, **Someone hears about late runs** (`deadline_alerts`, #110).
  Airflow 3 replaced SLAs with deadline alerts (Airflow 3.1 and later). The
  check warns when a DAG has none, and its recent runs usually take an hour
  or more, or its `dagrun_timeout` is over two hours: a run that is late but
  hasn't failed tells nobody. It passes when a deadline alert is set, and is
  skipped for short runs, when there is nothing to judge, and on an Airflow
  without deadline alerts. The run times come from the same run history as
  run health (the median of the last 20 successful runs in 30 days), read in
  one query for the fleet page; `dagwick check` has no run history, so it
  only judges `dagrun_timeout`. Checked how deadline alerts serialize on
  Airflow 3.1, 3.2, 3.3 and 3.4. Reliability, 5 points; it can be
  acknowledged with a reason that says how late runs are noticed instead.

- **Try it in one command.** `docker compose -f demo/compose.yaml up` starts a
  local Airflow 3 sandbox with the latest Dagwick release and the demo DAGs, on
  <http://localhost:8080> only.

### Changed

- **The Lantern Festival mood is now Lunar New Year** (`lunar-new-year`), the
  name most people know, and runs from New Year's Eve to the Lantern Festival
  on the 15th day instead of only that day. `lantern-festival` in
  `seasonal_moods` still works and means `lunar-new-year`.
- **Themes cost Airflow far less to show.** Newroz and Lunar New Year draw
  every picture once and move it with CSS transforms, which the browser does
  without redrawing anything, instead of animating inside the pictures. While
  they move, each adds about 4% of one CPU core, down from about 22% (Newroz)
  and 25% (Lunar New Year). They also come to rest about three minutes after
  a page loads, and a resting theme costs nothing, so an Airflow page left
  open all day isn't slowed down. All drawn themes now encode their pictures
  more compactly, so the snow theme's styles shrink from about 158 KB to
  110 KB and Halloween's from 86 KB to 67 KB.
- **The Themes page lists only themes you can apply** (Christmas snow,
  Halloween, Newroz, Lunar New Year). The "Coming soon" cards are gone; each
  of those themes appears there once its decorations are made. Dagwick's banner still dresses
  up on their dates.
- **Tested on Airflow 3.3 and 3.4** (#112). CI now runs the test suite on
  Airflow 3.1.8, 3.2.2, 3.3.2 and 3.4.0, and the development environment and
  `./dev/run.sh` use Airflow 3.4.0. No code changes were needed. On Airflow
  3.4 the Dagwick tab opens in the DAG page's side panel, like Airflow's own
  tabs.
- **Dagwick presents itself as a DAG linter.** The README and the PyPI
  summary now lead with linting and fixing DAG files; the Airflow UI is the
  other half. The pre-commit example uses `rev: v0.4.0`.
- **Email alerts count.** "Someone hears about failures" (`failure_alerts`)
  now also passes for tasks with an `email` and `email_on_failure`, and
  "Retries are visible" (`retry_alerts`) for an `email` with `email_on_retry`.
  The pass message says whether it found a callback or an email.
- **The README says up front that every check can be retuned:** weights,
  disabled checks and acknowledgements, plus defaults from shared
  `default_args` or `airflow.cfg`.

- **The repository moved to the `dagwick` organization:**
  <https://github.com/dagwick/dagwick>. Old links redirect. Releases up to
  0.3.x still verify against `ardalan-jalal/dagwick`, where they were signed.

- **Dagwick checks the same DAG permissions as Airflow.** Each endpoint now
  also requires the DAG sub-permissions core Airflow asks for before showing
  the same data:
  - the score needs DAG Code and Task Instances;
  - score history needs DAG Code and DAG Versions;
  - run health needs DAG Runs and Task Instances;
  - the fleet page needs all three.

  Before, plain DAG read was enough, so under the FAB auth manager a role
  without "DAG Code" could still see a DAG's ack comments and where its
  secrets are. Check custom roles; the default SimpleAuthManager doesn't
  separate these permissions, so nothing changes there. Found by
  a source audit with Cloudflare's security-audit skill.
- **Releases carry their build provenance as a file.** Next to the wheel, the
  sdist and their Sigstore bundles, the GitHub release now includes
  `dagwick-<version>.intoto.jsonl`, the same signed provenance GitHub stores
  for `gh attestation verify`. OpenSSF Scorecard's Signed-Releases check looks
  for it there.

### Fixed

- **`dagwick check dags/` named the wrong file for an import error** on
  Airflow 3.4 (`dags/dags/broken.py`), in the text output, in GitHub
  annotations and in SARIF.
- **The owner and tag filters on the fleet page can be cleared with one
  click:** while a filter is set, an × in the box resets it to "All owners" or
  "All tags".
- **The footer on the fleet page and the DAG tab** no longer says grades come
  only from "the latest parsed version" of each DAG. Two checks (sensors and
  late runs) also use recent runs, and the fleet footer now says that the
  success rates it shows don't change the grade.
- **Small hardening from a source security audit** (Cloudflare's
  security-audit skill):
  - **Ack reasons** are shown to everyone who can see a DAG's grade, so a
    credential pasted into a `# dagwick: ack` comment is now hidden, and
    reasons are capped at 200 characters.
  - **Secret findings** no longer repeat a dict key that isn't a plain name,
    since such a key could itself contain a credential.
  - **The theme middleware** now changes only Airflow's own `/ui/config`
    route (also under `[api] base_url`), not any path that ends the same way.
  - **`dev/run.sh`** binds the sandbox to `127.0.0.1`. Every visitor is an
    admin there, so it must not be reachable from the network.
  - **`scripts/fleet_review.py`** no longer resends the token when the server
    redirects, and refuses to send it over plain `http://` except to this
    machine.
- **Fixes for the rest of that audit:**
  - **Secret scan:** the connection-URI pattern took quadratic time on long
    strings like `a.a.a.…`, so a DAG file could stall the api-server while it
    scored. The pattern now has a fixed start and length caps. It also finds
    URIs whose scheme follows an underscore, such as `my_postgresql://`.
  - **The fleet page** now builds each DAG's cache key from its hash, read
    without its data, and loads and deserializes a DAG only when its score is
    not cached. Before, every request loaded up to 2,000 DAGs even with a
    warm cache.
  - **Check packs** load under a lock. A request that arrived while packs were
    importing could score with only part of the checks and cache that score.
  - **Releases** run in a protected `pypi` GitHub environment and refuse a tag
    whose commit is not on `main`. **Maintainers:** before the next release,
    create the environment and re-add the PyPI trusted publisher with
    environment `pypi` (see `RELEASING.md`), or the upload fails with
    `invalid-publisher`.

## [0.3.0] - 2026-11-10

### Added

- **Seasonal themes for all of Airflow** (`themes/`, config only): realistic
  snow, Halloween, Newroz and Kurdish Language Day as plain `[api] theme`
  files for Airflow 3.2+. The scenery is drawn behind the page, stops under
  reduced motion and loads nothing from the network. No plugin code.
- **Seasonal themes for all of Airflow, built in.** A new Themes tab next to
  Fleet lists them. By default each theme appears on its dates on every Airflow
  page and goes away afterwards, with nothing to set in Airflow's
  configuration. The first theme is Christmas snow (18 December to 2 January):
  snowflakes drift over Airflow, some carried sideways by the wind, snow
  settles on top of cards, and a drift lies along the bottom. The snow is moved
  by the graphics card, so pages stay smooth; clicks go through it, and viewers
  who prefer reduced motion get still snow. Each viewer can switch off "Show
  themes on their dates", and apply or remove any theme whenever they like; the
  change shows at once, without a reload. Choices are saved in their browser,
  and Dagwick still writes nothing to Airflow's database. Any theme the admin
  already set in Airflow is kept.
- **Halloween theme** (24 October to 1 November): dark bats flit about on
  their own random paths, beating their wings, ghosts drift across Airflow,
  embers rise, a full moon with seas, craters and thin clouds peeks from the
  corner, darkness closes in from the edges, glowing eyes blink in the fog along
  the bottom, a small cobweb hangs in the corner, black gnarled branches lie on
  top of the cards (like the snow at Christmas), and spiders dangle from them.
  Airflow's sidebar, with the user menu, always stays clear of the decorations.
  Switching between themes without a reload clears the old theme first.
- **The banner follows the theme.** When a seasonal theme is showing, by date
  or applied by the viewer, Dagwick's banner takes the matching seasonal look
  (Wick in a Santa hat with snow at Christmas, a witch hat and pumpkin at
  Halloween), whatever the `seasonal_moods` setting says.
- **Themes coming soon.** Newroz, Eid, Ramadan, Kurdish Language Day, New
  Year, Dagwick's birthday, Çarşema Sor, Diwali and the Lantern Festival are
  listed on the Themes page as "Coming soon", after Christmas and Halloween.
  They can't be applied until their decorations for all of Airflow are made;
  on their dates Dagwick's banner still dresses up (the seasonal mood), unless
  the viewer turned off "Show themes on their dates": that switch now turns off
  the banner's date-based look too. Eid
  and Ramadan follow the Islamic calendar, from a table of approximate dates
  for 2026-2031.
- **Sidebar icon in Airflow's style:** a candle outline in the same line style
  and colours as Airflow's own sidebar icons, with a version for dark mode, and
  white while Dagwick's page is open, like Airflow's highlighted items.
- **Download the fleet as CSV.** A button on the fleet page saves the DAGs
  shown (with the current search and filters) as a CSV file: dag_id, owners,
  tags, paused, score, grade, failing and warning checks, runs and success
  rate over 30 days. It is built in the browser from `/api/fleet`, so it holds
  only the DAGs the user may read. Cells that a spreadsheet would run as a
  formula are written as text.
- `/api/fleet` includes each DAG's `tags`.
- **Fleet data in a dashboard** (`docs/dashboards.md`): how to read
  `/dagwick/api/fleet` with an Airflow API token and feed it to Grafana, a
  warehouse or alerts. Dagwick does not add a metrics endpoint or push
  metrics: scrapers can't easily authenticate against Airflow 3, and the
  plugin makes no network calls.
- **Tune the scoring in `airflow.cfg`.** Three optional `[dagwick]` settings:
  `disabled_checks` leaves checks out of every score, `weights` changes how
  many points a check is worth, and `grades` sets the grade thresholds.
  Invalid values are logged and ignored. The DAG tab, the fleet page and
  `dagwick check` all follow them. See `docs/checks.md`.
- `/api/checks` shows each check's `default_weight` and whether it is
  `enabled`; `/api/config` includes the grade thresholds.
- **Check packs.** A guide, "Write a check pack", in `docs/checks.md`, and an
  example pack in `examples/dagwick-pack-example` with one check and its
  tests. The guide says which parts of the check interface are stable.
- Each check now records which pack it came from: `pack` in `/api/checks` and
  in score reports, and a tag on pack checks in the DAG tab.
- **Signed releases.** Each release now has a build provenance attestation,
  and its GitHub release carries the wheel, the sdist and their Sigstore
  bundles. See "Verify a release" in the README.

### Changed

- **New mascot and icon.** Dagwick's mascot is now Wick, a little flame on a
  candle stamped with a DAG: one more node lights up with every grade, and at F
  the flame is out and only smoke is left. The seasonal moods dress Wick up
  (a bonfire at Newroz, a pumpkin at Halloween, a fanous at Ramadan, a cupcake
  on its birthday, ...). The sidebar icon and the README banner match.
- `SECURITY.md` links the private reporting form and published advisories,
  and lists every `[dagwick]` setting.
- **Seasonal moods are on by default** (#35). `seasonal_moods` now defaults to
  `auto`, so Wick dresses up on each holiday's dates with nothing to configure.
  To keep the old behaviour, set `seasonal_moods = off`. Each viewer can still
  hide them with **Hide** on the greeting.
- **Three new moods** (#35): **Çarşema Sor**, the Yazidi New Year (red spring
  flowers, painted eggs, a flower crown for Wick), **Diwali** (Wick in a clay
  diya, marigold garlands, a row of lit diyas) and the **Lantern Festival**
  (a red-and-gold candle, red lanterns swinging, sky lanterns drifting up).
  Diwali and the Lantern Festival follow lunisolar calendars, so their dates
  are listed per year for 2026–2031. Each also appears on the Themes page
  as "Coming soon". A short festival wins over a longer one it falls in:
  Dagwick's birthday over Diwali 2026, Diwali over Halloween 2027, the Lantern
  Festival over Ramadan 2026.
- **Smoother mood scenes.** Falling snow and confetti, flying bats, rising
  balloons, embers and letters now move with GPU transforms instead of
  changing their position, so the page isn't laid out again on every frame.

### Fixed

- Newroz's embers in the banner never rose: Wick's own ember style overrode
  them. They now drift up again.
- A DAG file with a bare carriage return (`\r`) before a non-ASCII character
  could not be scored on Python 3.12: reading its `# dagwick: ack` comments
  crashed. Such a file is now scored as if it had no ack comments. Found by
  the new fuzz tests.
- **Phones and a narrow DAG panel.** Below about 440 px the header no longer
  clips the score ring and Wick's speech bubble: both shrink to fit side by
  side. On the fleet page the search box now spans the row below 720 px, as
  intended, instead of staying 260 px wide and pushing the DAG list past the
  edge. Found in the 0.2.0 QA (#34).
- `/dagwick/api/health` and `/dagwick/api/history` now return 404 for a DAG
  that does not exist, like `/dagwick/api/score`, instead of an empty 200. A
  typo in a script or dashboard now fails loudly (#60).
- The README now explains that Viewer and User roles need `can read on
  Plugins` (FAB) to see Dagwick's pages, and how to give it (#58).
- **Text contrast now meets WCAG AA (4.5:1).** The A–D grade badges use darker
  shades so their white letter is readable at small sizes, and small amber text
  in the light theme ("Dagwick", "Next step", "How to fix") uses a darker amber.
  Tab counts and "passed" chips are darker too. Bars and the score ring keep
  their colours (#59).
- **Themes apply without a hard refresh.** Airflow's `/ui/config` reply now
  says `Cache-Control: no-store` and `Vary: Cookie`, because it depends on the
  viewer's theme cookies: a browser or proxy can no longer keep showing the
  theme from before an Apply or Remove.
- **Halloween now decorates Airflow's sidebar too:** a dusk glow behind the
  icons, a cobweb in the corner by the logo and a spider letting itself down
  along the edge. Nothing covers the icons or the user menu, and clicks pass
  through.

## [0.2.0] - 2026-11-09

### Added

- **Seasonal moods (experimental, off by default).** During holidays the mascot dresses up and the page
  header gets an animated scene: falling snow at Christmas, bats at Halloween,
  bonfires and govend dancers at Newroz, Kurdish letters on Kurdish Language
  Day, lanterns at Ramadan, kulîçe at Eid, fireworks at New Year. Each mood
  shows a short English greeting. Decoration only: scores never change.
- One optional, non-secret setting: `[dagwick] seasonal_moods`
  (`off` by default | `auto` | a list of moods). Viewers can also hide moods for themselves.
- Preview any mood with `?dagwick_mood=<id>`.
- New check, **File named after the DAG**: warns when a DAG's file is not
  `<dag_id>.py`, so the code is easy to find from the DAG name. Files that
  define several DAGs (DAG factories) are skipped.
- Checks can take an optional second parameter, `context`, with facts that
  are not on the DAG itself (for example how many DAGs share its file).
- New checks that read the DAG file's source as Airflow stored it, without
  running it: **No `Variable.get` at parse time** and **Uses current Airflow
  imports** (paths Airflow itself marks as deprecated, with the new location).
- New check, **Fast to parse**: warns from 5 s and fails from 20 s, using the
  parse time Airflow records for each file.
- New category, **Performance**.
- `Context` gains `source` and `parse_seconds`.
- **Acknowledge a check on purpose.** A `# dagwick: ack <check> -- <reason>`
  comment in the DAG file marks a check the DAG breaks on purpose. It shows
  greyed out with the reason, is left out of the score and of "Most common
  issues", and is counted on the fleet page. Only 8 checks allow it
  (see `docs/checks.md`); a reason is required.
- New status `ack` in the API; check results gain `ack_reason` and `ack_note`.
  `@check` gains `acknowledgeable` and `ack_hint`.
- **No `Variable.get` at parse time** also checks the body of `@dag`
  functions, which runs on every parse; `@task` functions inside stay deferred.
- New check, **No secrets in the DAG file**, in a new **Security** category:
  flags string values assigned to secret-looking names (`password`, `token`,
  `api_key`, `client_secret`, ...), known credential formats (AWS key ids,
  private keys, GitHub and Slack tokens, Slack webhooks, Google API keys) and
  passwords inside connection URIs. Only the line and the kind are shown,
  never the value. It cannot be acknowledged.
- New check, **Sensors free their worker slot**: warns when a sensor that
  runs in poke mode typically waits a minute or more per run, holding a
  worker slot the whole time. Which tasks are sensors comes from the
  serialized DAG, how each one waits from the DAG source (`mode`,
  `deferrable`, `*Async` classes, `default_args`, `@task.sensor`), and how
  long it waits from the last 30 days of runs. Rescheduled sensors are proven
  by their `task_reschedule` rows. When the evidence is unclear the check
  skips instead of guessing. It can be acknowledged with a reason.
- `Context` gains `sensor_tasks`, `sensor_runs` and `default_deferrable`.
- **Run health** on the DAG tab, next to the score but not part of it: share
  of runs that succeeded, share of tasks that needed a retry, the typical
  run time with its trend (last 7 days against the rest of the window) and
  the last run, all over the last 30 days. The fleet page shows each DAG's
  success rate. Read from the runs Airflow already records; nothing is stored.
- New endpoint `GET /dagwick/api/health?dag_id=...`, behind the same DAG
  permission as `/api/score`.
- **Score history** on the DAG tab: the score of each of the last 20 DAG
  versions, re-scored from the serialized DAG and source code Airflow keeps
  for every version, with which checks started or stopped passing at each
  step. Nothing is stored by Dagwick; each version's score is cached in
  memory until that version's DAG or source changes (Airflow updates the
  newest version in place until the DAG runs again). Only code checks
  count (parse time and other run-time facts describe the present, not past
  versions).
- New endpoint `GET /dagwick/api/history?dag_id=...`, behind the same DAG
  permission as `/api/score`.
- **`dagwick check` command** and a **pre-commit hook**: grade DAG files
  before they are merged, with the same checks as the UI (acknowledgements,
  source checks and parse time included), and exit with status 1 below
  `--min-grade`, or 2 when a file fails to load. `--json` prints the reports.
  It imports the DAG files, so it is meant for developer machines and CI; the
  plugin itself still never runs DAG code.

### Fixed

- Fleet headline no longer contradicts the stats: it describes the average
  grade and then states how many DAGs need care.
- "need care" now counts grades C to F, so it and "healthy (A–B)" add up to
  the number of DAGs.
- Layout follows the width Dagwick actually has (container queries), so the
  DAG tab inside Airflow's split panel gets the narrow layout.
- Narrow screens: grade labels are no longer cut off, the lamp and score ring
  sit side by side, and the fleet's "Most common issues" moves below the list.
- Category cards no longer leave one card alone on the last row.
- Every failing check opens with its fix by default.
- On screens wider than 1440 px the page is centered instead of sticking to
  the left with empty space on the right.

## [0.1.0] - 2026-11-08

### Added

- **Dagwick tab** on every DAG page: a score from 0 to 100, a grade from A to F,
  a lantern mascot, the next step to the next grade, the affected tasks, and a
  fix with a copyable code example for every check that does not pass.
- **Fleet page** in the Airflow sidebar: every DAG the user can read, ranked by
  score, with grade filters, search, sort, and the most common issues.
- 14 built-in checks covering reliability, observability, scheduling,
  ownership and structure.
- `dagwick.checks` entry point so other packages can add or override checks.
- Scores reuse Airflow's own permission checks and are cached per DAG version.
