# Retry outcomes

Part of the **Run reliability** panel on a DAG's Dagwick tab. A retried task ends
green, so Airflow hides flakiness until it gets worse. Retries also hide tasks whose
retries don't help and only burn time before failing anyway. Retry outcomes tells
the two apart, per task, and shows what the retries cost. It is not part of the
score.

## What it shows

One row per task that retried in the newest 60 runs of the last 30 days:

| Column | Content |
| --- | --- |
| Task | the task id, linking to the log of its newest retried try |
| Retries | one mark per retried task instance, newest on the right: an **amber dot** when a retry recovered it, a **red square** when its retries ran out and it failed. The last 20, plus "+N" for older ones. |
| Pattern | **Failing**, **Flaky** or **Occasional** (below) |
| Outcome | "9 of 9 recovered" or "2 of 4 exhausted" |
| Retry overhead | the run time its retries added: from its first try's start to its final try's start, less the time it waited for a worker (counted under time lost) |

Failing tasks come first, then the largest retry overhead. The table shows five
tasks and opens to show the rest.

Under the table, a line counts **flaky runs**: failed runs followed by a successful
run of the same DAG version, so nothing in the code changed in between. Runs whose
version Airflow didn't record are left out, and when no run records it the line
isn't shown.

## Patterns

- **Failing**: at least one instance used up its retries and failed.
- **Flaky**: none failed, and the task retried in at least 10 % of the runs it ran
  in, or at least 3 times.
- **Occasional**: everything else, a rare one-off.

The thresholds are `FLAKY_SHARE_PCT` and `FLAKY_MIN_RETRIES` in
`src/dagwick/reliability.py`.

## What counts as a retry

- A task instance retried when its final try came after an automatic retry. Earlier
  tries come from `task_instance_history` (Airflow 3.1 to 3.3) or from archived
  `task_instance` rows (3.4).
- Its outcome is its final try's state: `success` recovered, `failed` exhausted. An
  instance that ended `upstream_failed` or `skipped` is never an outcome.
- A mapped task counts each map index on its own, in one row per task id.

## Manual clears are not retries

When a user clears a task instance, Airflow starts a new try, just like a retry.
Dagwick tells them apart by what Airflow records on each try, and leaves out every
try before the last clear:

- **`max_tries` changes.** On every supported version (3.1 to 3.4), a clear sets the
  new try's `max_tries` to the cleared try's number plus the task's `retries`. An
  automatic retry keeps `max_tries` as it was. Every try's row keeps its own
  `max_tries`, in the history table or the archived row, so a change between two
  successive tries means a clear.
- **A try after a success.** Airflow never retries a try that succeeded, so the next
  try was a clear, whatever `max_tries` says.

What does **not** help:

- **3.4's `archived_reason`** is `retry` both for an automatic retry and for clearing
  a finished task (both go through `prepare_db_for_next_try`), so Dagwick doesn't
  read it.
- **The earlier try's state** is `failed` both before an automatic retry and before
  clearing a failed task.

So most clears are told apart, but not all of them:

- A clear whose `max_tries` comes out the same as before is taken for a retry. That
  happens when a failed try is cleared while the DAG or task can't be loaded (Airflow
  then keeps the larger of the old `max_tries` and the try number), or when the
  task's `retries` setting changed so that the sum lands on the old value.
- Where `max_tries` isn't recorded (NULL), a failed try followed by another is taken
  for a retry.

Both are rare; when they happen, a cleared task shows up as one retry too many.
