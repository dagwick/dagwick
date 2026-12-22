# Run reliability

The **Run reliability** panel on a DAG's Dagwick tab answers two questions the score
can't: *can I rely on this DAG?* and *where do its runs lose time?* The score grades
how a DAG is written; this panel reads how it has actually run. It is **never part
of the score** and never changes the grade.

It covers the finished runs of the **last 30 days** and has four parts, top to
bottom:

1. the [summary strip](#summary-strip), with the [reliability level](#reliability-level);
2. the [critical path](#critical-path) of a typical run;
3. [duration drift](#duration-drift);
4. [retry outcomes](#retry-outcomes).

![The Run reliability panel on the demo DAG: an unreliable level, the critical path with build_report off it, duration drift putting the whole slowdown on transform_orders, and retry outcomes with a failing and a flaky task](screenshots/reliability.png)

The panel reads `GET /dagwick/api/reliability?dag_id=…`, with the same permissions
as the old Run health panel: read on the DAG, plus DAG Runs and Task Instances. The
fleet page shows each DAG's level and time lost too: see [The fleet page](#the-fleet-page).

To see every section with real runs that misbehave, start the sandbox from a clone
of this repository (`./dev/run.sh`) and unpause `demo_reliability`: it runs every
three minutes and has a flaky task, a failing one, one that slows down, a long task
off the critical path and two tasks queueing on a one-slot pool.

## What is read

- **Runs:** every finished run (`success` or `failed`) of the last 30 days. The
  summary strip and the level count all of them, however often the DAG runs: past
  **500** runs they are counted with SQL instead of read one by one. Duration drift
  reads the newest **500** (`chart_runs`; `truncated` says the window had more), so a
  DAG that runs every minute doesn't slow the page down.
- **Tries:** every try of every task of the newest **60** of those runs, earlier
  tries included (`task_instance_history` on Airflow 3.1 to 3.3, archived
  `task_instance` rows on 3.4). The critical path, time lost and retry outcomes use
  these. Reading every try of 500 runs would make a busy DAG slow; 60 is enough to
  see a pattern.
- **The task graph** of each DAG version those runs used, from the serialized DAG,
  so a run is read against the tasks it really had. Runs whose version Airflow
  didn't record use the latest graph.

All of it in at most four read-only queries (four more, all counts, for a DAG with more
than 500 runs in the window). Nothing is written and no DAG code
runs.

When the DAG is paused, a note under the title says so: the numbers cover the runs
from before it was paused.

## Reliability level

One word for the whole DAG: **Reliable**, **At risk**, **Unreliable**, or **Not
enough runs**. The first rule that matches wins:

| Level | When |
| --- | --- |
| Not enough runs | fewer than **10** finished runs in the 30 days |
| Unreliable | the last finished run failed, **or** under **90 %** of runs succeeded, **or** the data is stale (below) |
| Reliable | at least **98 %** of runs succeeded, **and** under **2 %** of tasks retried, **and** no failed run in the last **7** days |
| At risk | everything else |

The level comes with its reasons, all the rules that matched ("The last run failed",
"86.7% of runs succeeded (below 90%)"). For Reliable they are the rules it passed. The
panel shows them in the meter's tooltip, and the API returns them as `reasons`, each
a `code` (`last_run_failed`, `low_success_rate`, `stale`, `success_rate`,
`retry_rate`, `recent_failure`, `not_enough_runs`) and a `text`.

**Stale data** means the last success is older than two schedule intervals (an
hourly DAG with no success for over 2 hours), or there was no success in the window
and its first run is that old. The interval comes from the serialized timetable
(cron, `timedelta` and the common Airflow 3 timetables). A DAG without a schedule
(manual, asset-triggered) is never stale.

### Change the thresholds

Every number in the table is a setting. Set only the ones you want to change:

```ini
[dagwick]
reliability = reliable_success:98, unreliable_success:90, reliable_retry_rate:2, quiet_days:7, min_runs:10
```

or the environment variable `AIRFLOW__DAGWICK__RELIABILITY` with the same value.

| Name | Default | Meaning |
| --- | --- | --- |
| `reliable_success` | 98 | Reliable needs at least this success rate (%) |
| `unreliable_success` | 90 | Unreliable below this success rate (%) |
| `reliable_retry_rate` | 2 | Reliable needs a retry rate below this (%) |
| `quiet_days` | 7 | Reliable needs no failed run in this many days |
| `min_runs` | 10 | fewer finished runs than this: Not enough runs |

The percentages take 0 to 100; `quiet_days` and `min_runs` take whole numbers from 1.
An unknown name or an invalid value is logged and ignored, and that threshold keeps
its default.

For example, `reliability = reliable_success:99.5, quiet_days:14` asks more of a
Reliable DAG and leaves the rest as they are.

### How fresh the retry rate is

Counting retried tasks reads every task instance of the 30 days, which takes seconds on
a big database. Each api-server worker therefore keeps a DAG's counts for 10 minutes, so
the retry rate can be that old (on the DAG tab, only for DAGs with 500 finished runs or
more). After that, only the days whose runs changed are counted again, so the full count
happens once after a worker starts. Runs, last success, last failure and stale data are always read live. To change
it, set the seconds (0 counts every time):

```ini
[dagwick]
reliability_cache_seconds = 600
```

## Summary strip

| Number | What it is |
| --- | --- |
| Reliability | the level, as a three-step meter (Reliable, At risk, Unreliable; none lit for Not enough runs), with its reasons in the tooltip |
| Success rate | successful runs ÷ finished runs, with the count ("28/30") |
| Retry rate | task instances that took more than one try ÷ task instances that finished, over the window's runs. Amber at or above `reliable_retry_rate`. |
| Since last failure | time since the newest failed run ended, red when that is within `quiet_days`; "none in 30 days" when no run failed. |
| Lost to retries + queue | the time lost, below. Amber above 5 % of the total run time. |
| Last run | how long ago the newest run ended, with its state and a link to it. When the data is stale it says so instead: "Stale · last success 3 days ago, runs daily". |

### Time lost

Time a run spent not working: tries that failed and waited out their `retry_delay`
before the try that counted, and tasks waiting to start. Airflow shows each try on
its own but never adds this up.

- **Retries:** for a task that retried, from its first try's start to its final
  try's start: the failed tries' run time plus the `retry_delay` between them.
- **Queue:** from `queued_dttm` to `start_date`, waiting for a worker.
- **Scheduling:** from `scheduled_dttm` to `queued_dttm`, waiting for a pool slot
  or for `max_active_tasks` / `max_active_tis_per_dag(run)`, which the scheduler
  checks before it queues a try.

**Only the critical path counts.** Waiting on a task off the path didn't delay the
run, and counting parallel branches would add the same minutes twice. So time lost
is the sum, over the runs, of the waiting and retries of the tasks on each run's own
critical path. For a mapped task, only the instance that finished last counts: it
is the one that held the run up.

The total is measured on the newest 60 runs. When the window has more runs, it is
scaled up to all of them and marked as an estimate (`~1h 05m`). The tooltip splits
it into retries, queue and scheduling, names the task that lost the most, and gives
its share of the total run time.

## Critical path

The chain of tasks that decided how long a run took. A long task isn't a problem
when it runs beside a slower chain: making it faster saves nothing.

**How it is found.** Take the task that finished last. Of its upstream tasks that
had ended when it started, step to the one that finished last: it held this one up.
Repeat until a task that nothing held up. Ties go to the task that ran longer. A
mapped task is one bar, from its first instance's start to its last one's end.

**The run shown** is a real run, so every bar links to a real task instance: the
successful run of the last 7 days whose duration is closest to their median (the
newest on a tie). When no run succeeded in 7 days, the same over all 30, and the
subtitle says so.

**What is drawn**, one bar per task, in start order:

- on the critical path (in the text colour), or running in parallel (grey);
- waiting to start (hatched, amber), a retried bar (an amber dot) and failed tries
  (red);
- a task on the path in at least **50 %** of successful runs is drawn as critical
  even when this run took another way.

Every critical task is drawn, plus the **3** longest tasks off the path; the others
fold into one row ("+ 41 tasks in parallel"). Over **25** rows, the path folds by
task group, then into runs of consecutive tasks.

**Slack** is how much longer a task off the path could have taken before it delayed
the run. It is zero on the path. Under the chart, one sentence about the longest
task says whether speeding it up would help: "is 62 % of the run and on the critical
path", "is the longest task but off the critical path: optimising it saves 0 s", or
how often it is on the path.

## Duration drift

Is the typical run getting slower, and why? Airflow shows that runs got slower; it
never says which tasks or how much waiting caused it. Duration drift compares the
**typical run** (the median duration of successful runs) of two periods, `4m 28s →
5m 20s · +19 %`, and splits the change into what caused it, as a diverging bar
chart: slower to the right, faster to the left in green, waiting hatched amber.
Each row shows its signed seconds (`+58s`, `−8s`).

**The periods.** The last **7 days** against the rest of the 30-day window, when
each has at least **3** successful runs whose tries were read (the newest 60 runs).
A busy DAG whose 60 newest runs are all from the last week has no earlier runs with
tries, so its runs with tries are split in two halves by when they ended instead:
"older 30 runs → newer 30 runs". With fewer runs the card says "Not enough runs to
compare yet".

**What caused it.** Each successful run's duration is split along its own critical
path into parts that add up to it exactly: each path task's own run time, the
**retries** on it, **waiting** in the queue (scheduling delay and queue wait, as in
time lost), and the **time between tasks** (the scheduler's own latency). A part's
contribution is its median in the recent period minus its median in the prior one;
a task in a run where it isn't on the path counts 0, so a slower task off the path
contributes nothing, as it should: it didn't change the run time.

At most three contributors are drawn, the largest first; the rest are summed into
one "N others" row. Medians don't add up exactly, so any difference is shown as
**unattributed** rather than hidden: the rows always add up to the change. Hover a
row for its median before and now and how many runs each comes from. Click a task's
row to highlight it in the critical path.

One line says what the rows mean: "`transform_orders` accounts for the whole
slowdown" (one task with 90 % of it), "Half of the slowdown is time waiting in the
queue" (waiting with 40 % or more), or "No single task: the slowdown is spread across
14 tasks".

**Stable.** When the typical run changed by less than **10 %** and less than **30 s**,
one green line replaces the chart: "Stable · typical run 5m 20s, ±3 % vs the prior
3 weeks". Both limits, so a two-minute job isn't stable after +25 s and a three-hour
job isn't drifting after +40 s.

**Since when.** For the 7-day comparison, the daily medians of the window are split
in two where each side is closest to its own median. When the step between the two
explains at least **70 %** of the change, the header says when the new level began:
"slower since 26 Nov".

## Retry outcomes

Per task that retried in the newest 60 runs, whether its retries recovered it or
ran out:

- **Failing:** at least one instance used up its retries and failed.
- **Flaky:** none failed, and it retried in at least **10 %** of the runs it ran in,
  or at least **3** times.
- **Occasional:** everything else.

It also shows each task's retry overhead (the run time its retries added) and counts
**flaky runs**: failed runs followed by a successful run of the same DAG version.
Manual clears are not counted as retries. The full rules, and how clears are told
apart on each Airflow version, are in [Retry outcomes](retry-outcomes.md).

## The fleet page

The fleet page gives each DAG a **Reliability** and a **Time lost (30 d)** column,
adds **Least reliable** and **Most time lost** to the Sort menu, and has filter chips
(Unreliable, At risk, Reliable). A line above the list sums it up: "3 DAGs unreliable · 7 at risk ·
1h 42m lost to retries and queues in 30 days", with the three DAGs that lost the most
linked.

- **The level is the DAG tab's**, from the same rules and the same counts (every
  finished run of the last 30 days).
- **Time lost is estimated from each DAG's newest 10 runs**, not 60, and scaled to its
  window, using its latest task graph. The tooltip says when a figure is an estimate.
  It can differ a little from the DAG tab's, which reads more runs.
- It takes at most five queries for the whole fleet (four on Airflow 3.4), plus one or
  two for each 500 runs past the first 500 whose tries are read. On 300 DAGs with 30 to 60 runs each, that took 0.25 to 0.45 s on SQLite.
- When reliability can't be read, the page shows the grades as before. The fleet API
  adds a `reliability` key to each DAG: see
  [Fleet data in a dashboard](dashboards.md).

## Limits

- **60 runs of detail.** The critical path, time lost and retry outcomes read the
  tries of the newest 60 runs (10 on the fleet page). Older runs count only in the
  level and the summary strip's rates.
- **Queue times.** Some runs skip the scheduler's queue (`dag.test()`, some
  executors) and record no `queued_dttm`. When fewer than half the tries have one,
  time lost counts retries only and says "Queue times weren't recorded".
- **Deferred tasks.** A deferred try's time on its trigger is not waiting, and its
  wait before it first started is overwritten when it resumes, so its waiting is left
  out. Its retries still count.
- **Sensors in reschedule mode** keep the gaps between pokes by design: they never
  count as lost time, and the chart draws them as gaps.
- **Mapped tasks** are one bar and one row; in time lost only the instance that
  finished last counts.
- **Retry rate and clears.** The retry rate counts every task instance on its second
  try or later, so a manual clear counts there; retry outcomes leaves clears out.
- **Clock skew.** Workers and the scheduler have their own clocks; differences up to
  a second are ignored.
