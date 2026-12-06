import { useId, type ReactNode } from "react";

import { AirflowLink, runPath } from "../components";
import type {
  ReliabilityLevel,
  ReliabilityLevelName,
  ReliabilityRunRef,
  ReliabilitySummary,
  ReliabilityWindow,
  TimeLost,
} from "../types";
import { formatDuration, middleTruncate } from "./parts";

/** The meter's steps, best first. "Not enough runs" lights none of them. */
export const STEPS: { level: ReliabilityLevelName; label: string }[] = [
  { level: "reliable", label: "Reliable" },
  { level: "at_risk", label: "At risk" },
  { level: "unreliable", label: "Unreliable" },
];
/** Time lost turns amber above this share of the total run time (#169). */
export const LOST_SHARE_WARN_PCT = 5;

type Tone = "pass" | "warn" | "fail" | "muted";
const TONE: Record<ReliabilityLevelName, Tone> = {
  reliable: "pass",
  at_risk: "warn",
  unreliable: "fail",
  not_enough_runs: "muted",
};

const HOUR = 3600_000;
const DAY = 24 * HOUR;

/** Time between two instants as the strip writes it: 12 min, 5 h, 3 days. */
export function span(ms: number): string {
  const m = Math.max(ms, 0);
  if (m < HOUR) return `${Math.max(Math.round(m / 60_000), 0)} min`;
  if (m < 48 * HOUR) return `${Math.round(m / HOUR)} h`;
  const days = Math.round(m / DAY);
  return `${days} ${days === 1 ? "day" : "days"}`;
}

/** How often a DAG runs, from its expected interval (same words as the backend's verdict). */
export function every(seconds: number): string {
  const hours = seconds / 3600;
  if (hours < 0.75) return `every ${Math.max(Math.round(seconds / 60), 1)} min`;
  if (hours < 1.5) return "hourly";
  if (hours < 20) return `every ${Math.round(hours)} h`;
  if (hours < 36) return "daily";
  if (hours >= 5.5 * 24 && hours < 9 * 24) return "weekly";
  return `every ${Math.round(hours / 24)} days`;
}

const pct = (value: number) => `${Number.isInteger(value) ? value : value.toFixed(1)}%`;
const ago = (iso: string | null | undefined, now: number) => (iso ? now - Date.parse(iso) : null);

/** The success count: "28/30", "490/500+" when the window was cut at 500 runs. */
export function successCount(summary: ReliabilitySummary, window: ReliabilityWindow): string {
  return `${summary.succeeded}/${summary.succeeded + summary.failed}${window.truncated ? "+" : ""}`;
}

/** "Since last failure": its text and whether it is red (within the quiet days) or green (none in the window). */
export function sinceLastFailure(
  summary: ReliabilitySummary,
  window: ReliabilityWindow,
  now: number,
): { text: string; tone: Tone | null } {
  const since = ago(summary.last_failure?.end, now);
  if (!summary.last_failure) return { text: `none in ${window.days} days`, tone: summary.runs ? "pass" : null };
  if (since === null) return { text: "unknown", tone: null };
  return { text: span(since), tone: since < summary.quiet_days * DAY ? "fail" : null };
}

/** What the time-lost tooltip says, a line each: the parts, then the task that lost the most. */
export function lostLines(lost: TimeLost): string[] {
  const parts = lost.breakdown;
  const lines: string[] = [];
  if (parts) {
    lines.push(`Retries ${formatDuration(parts.retries)}`);
    if (parts.queue !== null) lines.push(`Queue ${formatDuration(parts.queue)}`);
    if (parts.scheduling !== null) lines.push(`Scheduling ${formatDuration(parts.scheduling)}`);
  }
  if (lost.reason === "no_queue_times") lines.push("Queue times weren't recorded: retries only");
  const top = lost.top_tasks[0];
  if (top) lines.push(`Most: ${middleTruncate(top.task_id)} (${formatDuration(top.seconds)})`);
  if (lost.share_pct !== null) lines.push(`${pct(lost.share_pct)} of total run time`);
  if (lost.estimated) lines.push("Estimated from the newest runs");
  return lines;
}

/** The last-run cell: "2 h ago", or, when the data is stale, why. */
export function lastRunText(summary: ReliabilitySummary, window: ReliabilityWindow, now: number): string {
  const fresh = summary.freshness;
  if (fresh?.stale && !fresh.no_schedule_reason) {
    const since = ago(summary.last_success?.end, now);
    const what = since === null ? `no success in ${window.days} days` : `last success ${span(since)} ago`;
    const runs = fresh.expected_interval_seconds ? `, runs ${every(fresh.expected_interval_seconds)}` : "";
    return `Stale · ${what}${runs}`;
  }
  const since = ago(summary.last_run?.end, now);
  return since === null ? "unknown" : `${span(since)} ago`;
}

/** Hover or focus shows the tooltip; screen readers get the same text through aria-describedby. */
function WithTip({ tip, label, children }: { tip: ReactNode; label: string; children: ReactNode }) {
  const id = `dagwick-rl-tip-${useId().replace(/[^a-zA-Z0-9_-]/g, "")}`;
  return (
    <span className="dagwick-rl-has-tip" tabIndex={0} aria-describedby={id} aria-label={label}>
      {children}
      <span className="dagwick-rl-tip" role="tooltip" id={id}>
        {tip}
      </span>
    </span>
  );
}

function Meter({ level }: { level: ReliabilityLevel }) {
  const why = level.level === "not_enough_runs" ? "Why no level?" : `Why ${level.label.toLowerCase()}?`;
  const tip = (
    <>
      <strong>{why}</strong>
      {level.reasons.map((r) => (
        <span key={r.code}>{r.text}</span>
      ))}
    </>
  );
  return (
    <div className="dagwick-rl-cell dagwick-rl-level">
      <span className="dagwick-rl-label">Reliability</span>
      <WithTip tip={tip} label={`Reliability: ${level.label}`}>
        <span className={`dagwick-rl-level-text dagwick-rl--${TONE[level.level]}`}>{level.label}</span>
        <span className="dagwick-rl-meter" aria-hidden="true">
          {STEPS.map((s) => (
            <span
              key={s.level}
              title={s.label}
              className={`dagwick-rl-step dagwick-rl-step--${TONE[s.level]}${s.level === level.level ? " dagwick-rl-step--on" : ""}`}
            />
          ))}
        </span>
      </WithTip>
    </div>
  );
}

function Metric({ label, value, tone, extra }: { label: string; value: ReactNode; tone?: Tone | null; extra?: ReactNode }) {
  return (
    <div className="dagwick-rl-cell">
      <span className="dagwick-rl-label">{label}</span>
      <span className={`dagwick-rl-value${tone ? ` dagwick-rl--${tone}` : ""}`}>
        {value}
        {extra && <span className="dagwick-rl-extra dagwick-muted">{extra}</span>}
      </span>
    </div>
  );
}

function StateIcon({ run }: { run: ReliabilityRunRef }) {
  const failed = run.state === "failed";
  return (
    <span className={`dagwick-rl-state dagwick-rl--${failed ? "fail" : "pass"}`} aria-label={run.state ?? "unknown"}>
      {failed ? "✕" : "✓"}
    </span>
  );
}

function LastRun({ summary, window, now, dagId }: { summary: ReliabilitySummary; window: ReliabilityWindow; now: number; dagId: string }) {
  const run = summary.last_run;
  const fresh = summary.freshness;
  const stale = Boolean(fresh?.stale && !fresh.no_schedule_reason);
  const text = lastRunText(summary, window, now);
  return (
    <div className="dagwick-rl-cell dagwick-rl-last">
      <span className="dagwick-rl-label">Last run</span>
      <span className={`dagwick-rl-value${stale ? " dagwick-rl--fail" : ""}`}>
        {run ? (
          <AirflowLink to={runPath(dagId, run.run_id)} className="dagwick-rl-run">
            <StateIcon run={run} />
            {text}
          </AirflowLink>
        ) : (
          <span className="dagwick-muted">none in {window.days} days</span>
        )}
        {fresh?.no_schedule_reason && <span className="dagwick-rl-extra dagwick-muted">no schedule</span>}
      </span>
    </div>
  );
}

function Lost({ lost }: { lost: TimeLost | null | undefined }) {
  const label = "Lost to retries + queue";
  if (!lost || lost.seconds === null)
    return <Metric label={label} value={<span className="dagwick-muted">unavailable</span>} />;
  const tone = lost.share_pct !== null && lost.share_pct > LOST_SHARE_WARN_PCT ? "warn" : null;
  const value = `${lost.estimated ? "~" : ""}${formatDuration(lost.seconds)}`;
  const tip = (
    <>
      {lostLines(lost).map((line) => (
        <span key={line}>{line}</span>
      ))}
    </>
  );
  return (
    <Metric
      label={label}
      tone={tone}
      value={
        <WithTip tip={tip} label={`${label}: ${value}`}>
          {value}
        </WithTip>
      }
    />
  );
}

/**
 * The top of the Run reliability panel (#169): can I rely on this DAG? The reliability
 * level as a three-step meter (its reasons in the tooltip), then success rate, retry
 * rate, time since the last failure, time lost to retries and queue (#168) and the last
 * run. Colour only where a value crosses a threshold, and never colour alone: the level
 * is always written out. Times are relative to when the response was made.
 */
export function SummaryStrip({
  level,
  summary,
  window,
  timeLost,
  dagId,
}: {
  level: ReliabilityLevel;
  summary: ReliabilitySummary;
  window: ReliabilityWindow;
  timeLost?: TimeLost | null;
  dagId: string;
}) {
  const now = Date.parse(window.generated_at);
  const retryWarn = summary.retry_rate !== null && summary.retry_rate >= level.thresholds.reliable_retry_rate;
  const failure = sinceLastFailure(summary, window, now);
  return (
    <section className="dagwick-rl" aria-label="Run reliability">
      <div className="dagwick-cp-head">
        <span className="dagwick-side-title">Run reliability</span>
        <span className="dagwick-muted">last {window.days} days · not part of the score</span>
      </div>
      <div className="dagwick-rl-strip">
        <Meter level={level} />
        <Metric
          label="Success rate"
          value={summary.success_rate === null ? "—" : pct(summary.success_rate)}
          extra={summary.runs ? successCount(summary, window) : null}
        />
        <Metric
          label="Retry rate"
          value={summary.retry_rate === null ? "—" : pct(summary.retry_rate)}
          tone={retryWarn ? "warn" : null}
        />
        <Metric label="Since last failure" value={failure.text} tone={failure.tone} />
        <Lost lost={timeLost} />
        <LastRun summary={summary} window={window} now={now} dagId={dagId} />
      </div>
    </section>
  );
}
