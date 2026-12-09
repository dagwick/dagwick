import { useId } from "react";

import type { DriftPeriod, DriftRow, DurationDrift as Section } from "../types";
import { QueueHatch, SectionHead, Tooltip, formatDuration, middleTruncate, svgId, withCode } from "./parts";

const MINUS = "−";
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** A signed duration: +58s, −8s, +1m 02s. */
export function signedDuration(seconds: number): string {
  return `${seconds < 0 ? MINUS : "+"}${formatDuration(Math.abs(seconds))}`;
}

/** A signed percentage: +19 %, −4 %. */
export function signedPct(pct: number): string {
  return `${pct < 0 ? MINUS : "+"}${Math.abs(Math.round(pct))} %`;
}

/** "2026-11-26" as "26 Nov". */
export function shortDate(iso: string): string {
  const [, month, day] = iso.split("-").map(Number);
  return `${day} ${MONTHS[month - 1]}`;
}

/** "prior 3 weeks → last 7 days", or for a busy DAG "older 30 runs → newer 30 runs". */
export function periodsText(data: Section, days: number): string {
  const p = data.periods;
  if (!p) return "";
  if (p.kind === "runs") return `older ${p.prior.runs} runs → newer ${p.recent.runs} runs`;
  const weeks = Math.round((days - p.recent_days) / 7);
  return `prior ${weeks} ${weeks === 1 ? "week" : "weeks"} → last ${p.recent_days} days`;
}

/** What a row is called. Task ids are wrapped in backticks (shown as code). */
export function rowLabel(row: DriftRow): string {
  switch (row.kind) {
    case "task":
      return `\`${middleTruncate(row.task_id ?? "")}\``;
    case "retries":
      return `retries on \`${middleTruncate(row.task_id ?? "", 24)}\``;
    case "waiting":
      return "waiting in the queue";
    case "gaps":
      return "time between tasks";
    case "others":
      return `${row.count ?? 0} other${row.count === 1 ? "" : "s"}`;
    case "unattributed":
      return "unattributed";
  }
}

const plain = (row: DriftRow) => rowLabel(row).replaceAll("`", "");

/** The tooltip lines of a row: its medians in each period, and how many runs they come from. */
export function rowFacts(row: DriftRow, prior: DriftPeriod, recent: DriftPeriod): string[] {
  const change = `${signedDuration(row.seconds)} on the typical run`;
  if (row.kind === "others") return [change, "the other tasks and waiting, together"];
  if (row.kind === "unattributed")
    return [change, "medians of the parts don't add up exactly to the median run; this is the difference"];
  return [
    change,
    `before: ${formatDuration(row.prior_seconds ?? 0)} (median of ${prior.detail_runs} runs)`,
    `now: ${formatDuration(row.recent_seconds ?? 0)} (median of ${recent.detail_runs} runs)`,
  ];
}

/** What the chart says, in one sentence: its aria-label. */
export function driftSummary(data: Section): string {
  const p = data.periods;
  if (!p || data.change_seconds === null) return "Duration drift";
  return `Typical run from ${formatDuration(p.prior.typical_seconds)} to ${formatDuration(p.recent.typical_seconds)}, ${signedDuration(data.change_seconds)}`;
}

function Row({
  row,
  scale,
  hatch,
  prior,
  recent,
  onSelect,
  selected,
}: {
  row: DriftRow;
  scale: number;
  hatch: string;
  prior: DriftPeriod;
  recent: DriftPeriod;
  onSelect?: (taskId: string | null) => void;
  selected?: string | null;
}) {
  const half = 50;
  const width = scale ? (Math.abs(row.seconds) / scale) * half : 0;
  const x = row.seconds < 0 ? half - width : half;
  const tone =
    row.kind === "waiting"
      ? "dagwick-drift-bar--waiting"
      : row.kind === "others" || row.kind === "unattributed"
        ? "dagwick-drift-bar--rest"
        : row.seconds < 0
          ? "dagwick-drift-bar--faster"
          : "dagwick-drift-bar--slower";
  const facts = rowFacts(row, prior, recent);
  const taskId = row.kind === "task" || row.kind === "retries" ? row.task_id : null;
  const isSelected = taskId !== null && taskId === selected;
  const name = <span className="dagwick-drift-name">{withCode(rowLabel(row))}</span>;
  return (
    <div className={`dagwick-drift-row${isSelected ? " dagwick-drift-row--selected" : ""}`}>
      {taskId && onSelect ? (
        <button
          type="button"
          className="dagwick-drift-pick"
          aria-pressed={isSelected}
          title={`Highlight ${taskId} in the critical path`}
          onClick={() => onSelect(isSelected ? null : taskId)}
        >
          {name}
        </button>
      ) : (
        name
      )}
      <Tooltip label={`${plain(row)}: ${facts.join(", ")}`} tip={facts.map((f) => <span key={f}>{f}</span>)}>
        <svg className="dagwick-drift-track" viewBox="0 0 100 10" preserveAspectRatio="none" aria-hidden="true" focusable="false">
          <line x1={half} x2={half} y1="0" y2="10" className="dagwick-drift-zero" />
          <rect
            x={x}
            y="1.5"
            width={Math.max(width, 0.6)}
            height="7"
            rx="1"
            className={`dagwick-drift-bar ${tone}`}
            fill={row.kind === "waiting" ? `url(#${hatch})` : undefined}
          />
        </svg>
      </Tooltip>
      <span className={`dagwick-drift-value dagwick-num${row.seconds < 0 ? " dagwick-drift-value--faster" : ""}`}>
        {signedDuration(row.seconds)}
      </span>
    </div>
  );
}

/** Every row as a table, for screen readers: the chart's text alternative. */
function RowTable({ data }: { data: Section }) {
  return (
    <table className="dagwick-sr-only">
      <caption>What changed the typical run, in seconds (positive made it slower)</caption>
      <thead>
        <tr>
          {["Part", "Change", "Before", "Now"].map((h) => (
            <th key={h} scope="col">
              {h}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {data.rows.map((row) => (
          <tr key={`${row.kind}/${row.task_id ?? ""}`}>
            <th scope="row">{plain(row)}</th>
            <td>{signedDuration(row.seconds)}</td>
            <td>{row.prior_seconds === undefined ? "" : formatDuration(row.prior_seconds)}</td>
            <td>{row.recent_seconds === undefined ? "" : formatDuration(row.recent_seconds)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** Whether the section has something to show (it draws nothing otherwise). */
export const hasDrift = (s: Section) => s.reason !== "no_runs";

/**
 * Duration drift (#171): how the typical run changed between two periods, split into
 * the tasks and waiting that caused it, as a diverging bar chart: slower to the right
 * (neutral), faster to the left (green), waiting hatched amber. The rows add up to the
 * change. Stable: one green line instead. Too few runs: one muted line. Clicking a
 * task's row highlights it in the critical path (`onSelect`).
 */
export function DurationDrift({
  data,
  days = 30,
  onSelect,
  selected = null,
}: {
  data: Section;
  days?: number;
  onSelect?: (taskId: string | null) => void;
  selected?: string | null;
}) {
  const hatch = svgId(useId(), "drift-hatch");
  if (!hasDrift(data)) return null;
  const p = data.periods;
  const head = <SectionHead title="Duration drift" subtitle="what changed the typical run" />;
  if (data.reason || !p || data.change_seconds === null) {
    return (
      <section className="dagwick-drift" aria-label="Duration drift">
        {head}
        <p className="dagwick-rv-line">Not enough runs to compare yet</p>
      </section>
    );
  }
  const period = periodsText(data, days);
  if (data.stable) {
    const pct = Math.abs(Math.round(data.change_pct ?? 0));
    return (
      <section className="dagwick-drift" aria-label="Duration drift">
        {head}
        <p className="dagwick-drift-stable">
          Stable · typical run {formatDuration(p.recent.typical_seconds)}, ±{pct} % vs the{" "}
          {p.kind === "days" ? period.split(" → ")[0] : `older ${p.prior.runs} runs`}
        </p>
      </section>
    );
  }
  const scale = Math.max(...data.rows.map((r) => Math.abs(r.seconds)), 0);
  const word = data.change_seconds > 0 ? "slower" : "faster";
  return (
    <section className="dagwick-drift" aria-label="Duration drift">
      {head}
      <p className="dagwick-drift-change">
        <span className="dagwick-num">
          {formatDuration(p.prior.typical_seconds)} → <strong>{formatDuration(p.recent.typical_seconds)}</strong>
        </span>
        {data.change_pct !== null && (
          <span className={`dagwick-drift-pct dagwick-num dagwick-drift-pct--${word}`}>{signedPct(data.change_pct)}</span>
        )}
        {data.change_point && (
          <span className="dagwick-drift-since">
            {word} since {shortDate(data.change_point.date)}
          </span>
        )}
      </p>
      {data.takeaway && <p className="dagwick-cp-takeaway">{withCode(data.takeaway.text)}</p>}
      <svg className="dagwick-cp-defs" width="0" height="0" aria-hidden="true" focusable="false">
        <defs>
          <QueueHatch id={hatch} />
        </defs>
      </svg>
      <div className="dagwick-drift-chart" role="group" aria-label={driftSummary(data)}>
        {data.rows.map((row) => (
          <Row
            key={`${row.kind}/${row.task_id ?? ""}`}
            row={row}
            scale={scale}
            hatch={hatch}
            prior={p.prior}
            recent={p.recent}
            onSelect={onSelect}
            selected={selected}
          />
        ))}
      </div>
      <p className="dagwick-drift-foot">typical run · {period}</p>
      <RowTable data={data} />
    </section>
  );
}
