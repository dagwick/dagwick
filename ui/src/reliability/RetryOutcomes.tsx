import { useState } from "react";

import { AirflowLink } from "../components";
import type { RetryMark, RetryOutcomes as Section, RetryTask } from "../types";
import { taskInstancePath } from "./CriticalPath";
import { formatDuration, middleTruncate } from "./parts";

/** Rows shown before "+ N more". */
export const TOP_ROWS = 5;
/** Marks drawn per row; older ones become "+N". */
export const MAX_MARKS = 20;

const PATTERN = { failing: "Failing", flaky: "Flaky", occasional: "Occasional" } as const;
const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** The Airflow page with the log of the task's newest retried try. */
export function logPath(dagId: string, task: RetryTask): string {
  const { run_id, map_index, try_number } = task.latest;
  return `${taskInstancePath(dagId, run_id, { task_id: task.task_id, map_index })}?try_number=${try_number}`;
}

/** "9 of 9 recovered" or, when any ran out, "2 of 4 exhausted". */
export function outcomeText(task: RetryTask): string {
  return task.exhausted
    ? `${task.exhausted} of ${task.retried} exhausted`
    : `${task.recovered} of ${task.retried} recovered`;
}

/** What the tooltip and screen readers add about a row. */
export function describe(task: RetryTask): string[] {
  const lines = [`retried in ${task.retried_runs} of ${plural(task.runs, "run")}`];
  if (task.mapped) lines.push(`×${task.mapped} mapped`);
  lines.push(`${task.recovered} recovered on retry, ${task.exhausted} retries exhausted`);
  return lines;
}

/** The marks a row draws (the newest MAX_MARKS) and how many older ones become "+N". */
export function shownMarks(task: RetryTask): { marks: RetryMark[]; more: number } {
  const marks = task.marks.slice(-MAX_MARKS);
  return { marks, more: Math.max(task.retried - marks.length, 0) };
}

/** One mark: a round amber dot when a retry recovered, a red square when retries ran out. */
export function Mark({ outcome }: { outcome: RetryMark["outcome"] }) {
  return (
    <svg className="dagwick-ro-mark" width="10" height="10" aria-hidden="true" focusable="false">
      {outcome === "recovered" ? (
        <circle cx="5" cy="5" r="4" className="dagwick-ro-mark--recovered" />
      ) : (
        <rect x="1" y="1" width="8" height="8" rx="1" className="dagwick-ro-mark--exhausted" />
      )}
    </svg>
  );
}

function Marks({ task }: { task: RetryTask }) {
  const { marks, more } = shownMarks(task);
  return (
    <span className="dagwick-ro-marks">
      {more > 0 && <span className="dagwick-ro-more-marks">+{more}</span>}
      {marks.map((m, i) => (
        <Mark key={`${m.run_id}/${m.map_index}/${i}`} outcome={m.outcome} />
      ))}
    </span>
  );
}

function Row({ task, dagId }: { task: RetryTask; dagId: string }) {
  const lines = describe(task);
  const outcome = task.exhausted ? "exhausted" : "recovered";
  return (
    <tr title={lines.join(" · ")}>
      <th scope="row" className="dagwick-ro-task">
        <AirflowLink to={logPath(dagId, task)} aria-label={`${task.task_id}: log of the newest retried try`}>
          {middleTruncate(task.task_id)}
        </AirflowLink>
      </th>
      <td aria-label={lines.join(", ")}>
        <Marks task={task} />
      </td>
      <td>
        <span className={`dagwick-ro-tag dagwick-ro-tag--${task.pattern}`}>{PATTERN[task.pattern]}</span>
      </td>
      <td className={`dagwick-ro-outcome--${outcome}`}>{outcomeText(task)}</td>
      <td className="dagwick-ro-overhead">
        <strong>{formatDuration(task.overhead_seconds)}</strong> of run time
      </td>
    </tr>
  );
}

/** "2 failed runs recovered on the next run without a code change", or nothing. */
export function flakyRunsText(data: Section): string | null {
  const n = data.flaky_runs?.recovered ?? 0;
  if (!n) return null;
  return `${plural(n, "failed run")} recovered on the next run without a code change.`;
}

/**
 * Retry outcomes (#172): per task that retried, whether its retries recovered it
 * (amber dot) or ran out (red square), tagged Failing, Flaky or Occasional, with the
 * run time the retries cost. Takes the "retries" section of the Run reliability
 * response; draws nothing when it has a `reason`.
 */
export function RetryOutcomes({
  data,
  dagId,
  days = 30,
  expanded: initiallyExpanded = false,
}: {
  data: Section;
  dagId: string;
  days?: number;
  expanded?: boolean;
}) {
  const [expanded, setExpanded] = useState(initiallyExpanded);
  if (data.reason) return null;
  const footer = flakyRunsText(data);
  const rows = expanded ? data.tasks : data.tasks.slice(0, TOP_ROWS);
  const hidden = data.tasks.length - rows.length;
  return (
    <section className="dagwick-ro" aria-label="Retry outcomes">
      <div className="dagwick-ro-head">
        <span className="dagwick-side-title">Retry outcomes</span>
        <span className="dagwick-muted">flaky vs failing tasks · last {days} days</span>
      </div>
      {data.tasks.length === 0 ? (
        <p className="dagwick-ro-empty">No task needed a retry in {days} days</p>
      ) : (
        <>
          <table className="dagwick-ro-table">
            <thead>
              <tr>
                {["Task", "Retries", "Pattern", "Outcome", "Retry overhead"].map((h) => (
                  <th key={h} scope="col">
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((task) => (
                <Row key={task.task_id} task={task} dagId={dagId} />
              ))}
            </tbody>
          </table>
          {hidden > 0 && (
            <button type="button" className="dagwick-ro-more" onClick={() => setExpanded(true)}>
              + {hidden} more
            </button>
          )}
          <ul className="dagwick-cp-legend" aria-label="Legend">
            <li>
              <Mark outcome="recovered" /> recovered on retry
            </li>
            <li>
              <Mark outcome="exhausted" /> retries exhausted
            </li>
          </ul>
        </>
      )}
      {footer && <p className="dagwick-ro-footer">{footer}</p>}
    </section>
  );
}
