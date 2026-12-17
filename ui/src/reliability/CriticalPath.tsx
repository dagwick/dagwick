import { useId } from "react";

import { AirflowLink } from "../components";
import type { CriticalPath as Section, CriticalPathTask as Task } from "../types";
import { QueueHatch, SectionHead, Swatch, formatDuration, middleTruncate, svgId, withCode } from "./parts";

/** The chart draws at most this many rows; beyond it, the critical path folds by task group. */
export const MAX_ROWS = 25;
/** Tasks off the critical path that keep a row of their own: the longest ones. */
export const LONGEST_OFF_PATH = 3;

/** A row of the chart: one task, or tasks folded into one row that opens to list them. */
export type ChartRow = { kind: "task"; task: Task } | { kind: "fold"; label: string; tasks: Task[]; critical: boolean };

const byStart = (a: Task, b: Task) => a.start - b.start || a.task_id.localeCompare(b.task_id);
const length = (t: Task) => t.end - t.start;
const firstStart = (row: ChartRow) => (row.kind === "task" ? row.task.start : Math.min(...row.tasks.map((t) => t.start)));

/** Consecutive tasks of one task group as one row. */
function byGroup(tasks: Task[]): ChartRow[] {
  const rows: ChartRow[] = [];
  for (const task of tasks) {
    const last = rows[rows.length - 1];
    if (task.group && last?.kind === "fold" && last.label === task.group) last.tasks.push(task);
    else if (task.group && last?.kind === "task" && last.task.group === task.group)
      rows[rows.length - 1] = { kind: "fold", label: task.group, tasks: [last.task, task], critical: true };
    else rows.push({ kind: "task", task });
  }
  return rows;
}

/** Consecutive rows merged until at most `room` are left. */
function inRuns(rows: ChartRow[], room: number): ChartRow[] {
  const size = Math.ceil(rows.length / Math.max(room, 1));
  const merged: ChartRow[] = [];
  for (let i = 0; i < rows.length; i += size) {
    const part = rows.slice(i, i + size);
    const tasks = part.flatMap((r) => (r.kind === "task" ? [r.task] : r.tasks));
    merged.push(
      part.length === 1
        ? part[0]
        : { kind: "fold", label: `${tasks[0].task_id} … ${tasks[tasks.length - 1].task_id}`, tasks, critical: true },
    );
  }
  return merged;
}

/**
 * The rows the chart draws (#170): every critical task, the LONGEST_OFF_PATH longest
 * tasks off the path, and one row for the others ("+ 41 tasks in parallel"). When that
 * is more than `max` rows, the critical path folds by task group, then in runs of
 * consecutive tasks. Rows are in start order; the folded parallel tasks come last.
 */
export function chartRows(tasks: Task[], max = MAX_ROWS): ChartRow[] {
  const critical = tasks.filter((t) => t.critical).sort(byStart);
  const off = tasks.filter((t) => !t.critical).sort((a, b) => length(b) - length(a) || byStart(a, b));
  const longest = off.slice(0, LONGEST_OFF_PATH);
  const rest = off.slice(LONGEST_OFF_PATH).sort(byStart);
  const room = max - longest.length - (rest.length ? 1 : 0);
  let path: ChartRow[] = critical.map((task) => ({ kind: "task", task }));
  if (path.length > room) path = byGroup(critical);
  if (path.length > room) path = inRuns(path, room);
  const rows = [...path, ...longest.map((task): ChartRow => ({ kind: "task", task }))].sort(
    (a, b) => firstStart(a) - firstStart(b),
  );
  if (rest.length) {
    const label = `+ ${rest.length} ${rest.length === 1 ? "task" : "tasks"} in parallel`;
    rows.push({ kind: "fold", label, tasks: rest, critical: false });
  }
  return rows;
}

/** Airflow 3's page for a task instance. */
export function taskInstancePath(dagId: string, runId: string, task: Pick<Task, "task_id" | "map_index">): string {
  const e = encodeURIComponent;
  const path = `/dags/${e(dagId)}/runs/${e(runId)}/tasks/${e(task.task_id)}`;
  return task.map_index >= 0 ? `${path}/mapped/${task.map_index}` : path;
}

/** What the tooltip and screen readers say about a task, one fact a line. */
export function describe(task: Task): string[] {
  const lines = [
    `${formatDuration(length(task))}, from ${formatDuration(task.start)} to ${formatDuration(task.end)}`,
  ];
  if (task.waiting) lines.push(`waited ${formatDuration(task.waiting)} before it started`);
  if (task.tries > 1) lines.push(`${task.tries} tries`);
  if (task.mapped) lines.push(`${task.mapped} mapped instances`);
  if (task.gaps.length) lines.push("lighter: deferred, or between sensor pokes");
  if (task.setup) lines.push("setup task");
  if (task.teardown) lines.push("teardown task");
  const share = `on the critical path in ${task.on_path_pct} % of runs`;
  if (task.on_path) lines.push(share);
  else if (task.critical) lines.push(`${share}, not in this one`);
  else {
    if (task.slack !== null) lines.push(`${formatDuration(task.slack)} of slack`);
    if (task.on_path_pct > 0) lines.push(share);
  }
  return lines;
}

/** The bar's span minus `gaps`: time spent deferred or between pokes (drawn lighter) and between tries (hatched). */
export function solidSpans(start: number, end: number, gaps: [number, number][]): [number, number][] {
  const spans: [number, number][] = [];
  let from = start;
  for (const [a, b] of [...gaps].sort((x, y) => x[0] - y[0])) {
    if (a > from) spans.push([from, Math.min(a, end)]);
    from = Math.max(from, b);
  }
  if (from < end) spans.push([from, end]);
  return spans.length || start < end ? spans : [[start, end]];
}

type Bar = Pick<Task, "start" | "end" | "waiting" | "failed" | "between_tries" | "gaps" | "critical">;

function Track({ bar, duration, hatch }: { bar: Bar; duration: number; hatch: string }) {
  const at = (s: number) => `${(Math.min(Math.max(s / duration, 0), 1) * 100).toFixed(2)}%`;
  const width = (a: number, b: number) =>
    `${Math.max(((Math.min(b, duration) - Math.max(a, 0)) / duration) * 100, 0.4).toFixed(2)}%`;
  const tone = bar.critical ? " dagwick-cp-bar--critical" : "";
  return (
    <svg className="dagwick-cp-track" width="100%" height="14" aria-hidden="true" focusable="false">
      {bar.waiting ? (
        <rect
          className="dagwick-cp-wait"
          x={at(bar.start - bar.waiting)}
          width={width(bar.start - bar.waiting, bar.start)}
          y="2"
          height="10"
          fill={`url(#${hatch})`}
        />
      ) : null}
      {bar.between_tries.map(([a, b]) => (
        <rect key={`w${a}`} className="dagwick-cp-wait" x={at(a)} width={width(a, b)} y="2" height="10" fill={`url(#${hatch})`} />
      ))}
      {solidSpans(bar.start, bar.end, [...bar.gaps, ...bar.between_tries]).map(([a, b]) => (
        <rect key={`s${a}`} className={`dagwick-cp-bar${tone}`} x={at(a)} width={width(a, b)} y="2" height="10" rx="1.5" />
      ))}
      {bar.gaps.map(([a, b]) => (
        <rect key={`g${a}`} className={`dagwick-cp-gap${tone}`} x={at(a)} width={width(a, b)} y="4" height="6" rx="1" />
      ))}
      {bar.failed.map(([a, b]) => (
        <rect key={`f${a}`} className="dagwick-cp-fail" x={at(a)} width={width(a, b)} y="2" height="10" rx="1.5" />
      ))}
      {bar.failed.map(([, b]) => (
        <circle key={`r${b}`} className="dagwick-cp-retry" cx={at(b)} cy="7" r="3.5" />
      ))}
    </svg>
  );
}

type RowProps = { runId: string; dagId: string; duration: number; hatch: string; highlight: string | null };

function TaskRow({ task, ...p }: { task: Task } & RowProps) {
  const lines = describe(task);
  return (
    <AirflowLink
      to={taskInstancePath(p.dagId, p.runId, task)}
      className={`dagwick-cp-row${task.critical ? " dagwick-cp-row--critical" : ""}${
        task.task_id === p.highlight ? " dagwick-cp-row--highlight" : ""
      }`}
      aria-label={`${task.task_id}: ${lines.join(", ")}`}
    >
      <span className="dagwick-cp-name">
        <span className="dagwick-cp-id">{middleTruncate(task.task_id)}</span>
        {task.setup && <span className="dagwick-cp-tag">setup</span>}
        {task.teardown && <span className="dagwick-cp-tag">teardown</span>}
        {task.mapped !== null && <span className="dagwick-cp-tag">×{task.mapped}</span>}
      </span>
      <Track bar={task} duration={p.duration} hatch={p.hatch} />
      <span className="dagwick-cp-tip" aria-hidden="true">
        <code>{task.task_id}</code>
        {lines.map((line) => (
          <span key={line}>{line}</span>
        ))}
      </span>
    </AirflowLink>
  );
}

function FoldRow({ row, ...p }: { row: Extract<ChartRow, { kind: "fold" }> } & RowProps) {
  const start = Math.min(...row.tasks.map((t) => t.start));
  const end = Math.max(...row.tasks.map((t) => t.end));
  const count = `${row.tasks.length} tasks`;
  const name = row.critical ? `${row.label} · ${count}` : row.label;
  const facts = row.critical
    ? [`${count} on the critical path`, `${formatDuration(end - start)}, from ${formatDuration(start)} to ${formatDuration(end)}`]
    : ["off the critical path", "open to list them"];
  const bar: Bar = { start, end, waiting: null, failed: [], between_tries: [], gaps: [], critical: row.critical };
  return (
    <details className="dagwick-cp-fold" open={row.tasks.some((t) => t.task_id === p.highlight) || undefined}>
      <summary
        className={`dagwick-cp-row${row.critical ? " dagwick-cp-row--critical" : ""}`}
        aria-label={`${name}: ${facts.join(", ")}`}
      >
        <span className="dagwick-cp-name">
          <span className="dagwick-cp-caret" aria-hidden="true">
            ▸
          </span>
          <span className="dagwick-cp-id">{middleTruncate(name)}</span>
        </span>
        <Track bar={bar} duration={p.duration} hatch={p.hatch} />
        <span className="dagwick-cp-tip" aria-hidden="true">
          <code>{row.label}</code>
          {facts.map((line) => (
            <span key={line}>{line}</span>
          ))}
        </span>
      </summary>
      <div className="dagwick-cp-folded">
        {row.tasks.map((task) => (
          <TaskRow key={task.task_id} task={task} {...p} />
        ))}
      </div>
    </details>
  );
}

function Legend({ hatch }: { hatch: string }) {
  return (
    <ul className="dagwick-cp-legend" aria-label="Legend">
      <li>
        <Swatch kind="critical" /> on critical path
      </li>
      <li>
        <Swatch kind="parallel" /> runs in parallel
      </li>
      <li>
        <Swatch kind="waiting" hatch={hatch} /> waiting to start
      </li>
      <li>
        <Swatch kind="retry" /> retried
      </li>
      <li>
        <Swatch kind="failed" /> failed try
      </li>
    </ul>
  );
}

/** What the chart shows, in one sentence: its aria-label. */
export function chartSummary(data: Section): string {
  const on = data.tasks.filter((t) => t.on_path).length;
  const tasks = `${data.tasks.length} ${data.tasks.length === 1 ? "task" : "tasks"}`;
  return `Critical path of run ${data.run_id}: ${on} of ${tasks} on the path, the run took ${formatDuration(data.duration_seconds ?? 0)}`;
}

/** Every task, with its times, for screen readers: the chart's text alternative. */
function TaskTable({ data }: { data: Section }) {
  return (
    <table className="dagwick-sr-only">
      <caption>Tasks of run {data.run_id}, times after the run started</caption>
      <thead>
        <tr>
          {["Task", "Start", "End", "Duration", "Waiting", "Tries", "On the critical path", "Slack"].map((h) => (
            <th key={h} scope="col">
              {h}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {[...data.tasks].sort(byStart).map((t) => (
          <tr key={t.task_id}>
            <th scope="row">{t.task_id}</th>
            <td>{formatDuration(t.start)}</td>
            <td>{formatDuration(t.end)}</td>
            <td>{formatDuration(length(t))}</td>
            <td>{t.waiting === null ? "unknown" : formatDuration(t.waiting)}</td>
            <td>{t.tries}</td>
            <td>{`${t.on_path ? "yes" : "no"}, in ${t.on_path_pct} % of runs`}</td>
            <td>{t.slack === null ? "none" : formatDuration(t.slack)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/**
 * The critical path of a typical run (#170): one real run as a Gantt chart, with the
 * tasks that decided its duration drawn as critical. Takes the "critical_path" section
 * of the Run reliability response and draws nothing when it has no run (`reason`).
 * `highlight` marks one task (picked in duration drift), opening its fold if it has one.
 */
export function CriticalPath({
  data,
  dagId,
  highlight = null,
}: {
  data: Section;
  dagId: string;
  highlight?: string | null;
}) {
  const hatch = svgId(useId(), "hatch");
  const { run_id: runId, duration_seconds: duration } = data;
  if (data.reason || !runId || !duration) return null;
  const props: RowProps = { runId, dagId, duration, hatch, highlight };
  return (
    <section className="dagwick-cp" aria-label="Critical path">
      <SectionHead
        title="Critical path"
        subtitle={`tasks that determine run duration · typical run${data.fallback ? ", none succeeded in the last 7 days" : ""}`}
      />
      {data.takeaway && <p className="dagwick-cp-takeaway">{withCode(data.takeaway.text)}</p>}
      <svg className="dagwick-cp-defs" width="0" height="0" aria-hidden="true" focusable="false">
        <defs>
          <QueueHatch id={hatch} />
        </defs>
      </svg>
      <div className="dagwick-cp-chart" role="group" aria-label={chartSummary(data)}>
        {chartRows(data.tasks).map((row) =>
          row.kind === "task" ? (
            <TaskRow key={row.task.task_id} task={row.task} {...props} />
          ) : (
            <FoldRow key={row.label} row={row} {...props} />
          ),
        )}
        <div className="dagwick-cp-axis" aria-hidden="true">
          <span />
          <span className="dagwick-cp-ticks">
            <span>0s</span>
            <span>{formatDuration(duration / 2)}</span>
            <span>{formatDuration(duration)}</span>
          </span>
        </div>
      </div>
      <Legend hatch={hatch} />
      <TaskTable data={data} />
    </section>
  );
}
