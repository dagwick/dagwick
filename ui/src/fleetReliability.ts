import { formatDuration } from "./reliability/parts";
import type { FleetDag, ReliabilityLevelName } from "./types";

/**
 * Run reliability on the fleet page (#176): where is the platform bleeding? Each DAG's
 * reliability level and time lost come with the fleet response (no request per DAG);
 * this module sums, sorts and words them.
 */

/** Least reliable first; DAGs without a level last. */
export const LEVEL_ORDER: Record<ReliabilityLevelName, number> = {
  unreliable: 0,
  at_risk: 1,
  reliable: 2,
  not_enough_runs: 3,
};
/** The levels the filter chips offer, worst first. */
export const FILTER_LEVELS = ["unreliable", "at_risk", "reliable"] as const;
export type FilterLevel = (typeof FILTER_LEVELS)[number];
export const LEVEL_LABEL: Record<ReliabilityLevelName, string> = {
  unreliable: "Unreliable",
  at_risk: "At risk",
  reliable: "Reliable",
  not_enough_runs: "Not enough runs",
};
/** DAGs named in the summary line as losing the most time. */
export const TOP_LOSERS = 3;

const lostSeconds = (d: FleetDag): number | null => d.reliability?.time_lost?.seconds ?? null;
const levelRank = (d: FleetDag) => (d.reliability ? LEVEL_ORDER[d.reliability.level] : 4);

/** Sort: least reliable first; within a level, more time lost first, then the lower score. */
export function byReliability(a: FleetDag, b: FleetDag): number {
  return (
    levelRank(a) - levelRank(b) ||
    (lostSeconds(b) ?? -1) - (lostSeconds(a) ?? -1) ||
    a.score - b.score ||
    a.dag_id.localeCompare(b.dag_id)
  );
}

/** Sort: most time lost first; DAGs without a figure last. */
export function byTimeLost(a: FleetDag, b: FleetDag): number {
  return (lostSeconds(b) ?? -1) - (lostSeconds(a) ?? -1) || a.dag_id.localeCompare(b.dag_id);
}

export interface FleetReliabilitySummary {
  /** DAGs with a level (the server sent one). */
  known: number;
  counts: Record<ReliabilityLevelName, number>;
  /** Time lost summed over the DAGs, and whether any of it is estimated. */
  lostSeconds: number;
  estimated: boolean;
  /** The DAGs that lost the most, most first (only those that lost any). */
  top: { dagId: string; seconds: number }[];
}

export function summarise(dags: FleetDag[]): FleetReliabilitySummary {
  const counts: Record<ReliabilityLevelName, number> = { unreliable: 0, at_risk: 0, reliable: 0, not_enough_runs: 0 };
  let known = 0;
  let lost = 0;
  let estimated = false;
  for (const d of dags) {
    if (!d.reliability) continue;
    known += 1;
    counts[d.reliability.level] += 1;
    const t = d.reliability.time_lost;
    if (t?.seconds) {
      lost += t.seconds;
      estimated ||= t.estimated;
    }
  }
  const top = dags
    .filter((d) => (lostSeconds(d) ?? 0) > 0)
    .sort(byTimeLost)
    .slice(0, TOP_LOSERS)
    .map((d) => ({ dagId: d.dag_id, seconds: lostSeconds(d)! }));
  return { known, counts, lostSeconds: lost, estimated, top };
}

const dags = (n: number) => `${n} ${n === 1 ? "DAG" : "DAGs"}`;

/** "3 DAGs unreliable · 7 at risk · 1h 42m lost to retries and queues in 30 days". */
export function summaryLine(s: FleetReliabilitySummary, days = 30): string {
  const parts = [`${dags(s.counts.unreliable)} unreliable`, `${s.counts.at_risk} at risk`];
  const lost = s.lostSeconds > 0 ? `${s.estimated ? "~" : ""}${formatDuration(s.lostSeconds)}` : "nothing";
  parts.push(`${lost} lost to retries and queues in ${days} days`);
  return parts.join(" · ");
}

/** A DAG's time lost as its cell shows it: "12m 34s", "~1h 05m" when estimated, "–" when unknown. */
export function lostText(d: FleetDag): string {
  const t = d.reliability?.time_lost;
  if (!t || t.seconds === null) return "–";
  // Nothing lost is nothing, however few runs were read.
  return `${t.estimated && t.seconds > 0 ? "~" : ""}${formatDuration(t.seconds)}`;
}

/** The time-lost tooltip: the parts, then where the number comes from. */
export function lostTip(d: FleetDag): string {
  const t = d.reliability?.time_lost;
  if (!t) return "Time lost is unknown: this DAG's tasks couldn't be read";
  if (t.seconds === null) return "No finished runs in 30 days";
  const lines: string[] = [];
  if (t.breakdown) {
    lines.push(`Retries ${formatDuration(t.breakdown.retries)}`);
    if (t.breakdown.queue !== null) lines.push(`Queue ${formatDuration(t.breakdown.queue)}`);
    if (t.breakdown.scheduling !== null) lines.push(`Scheduling ${formatDuration(t.breakdown.scheduling)}`);
  }
  if (t.reason === "no_queue_times") lines.push("Queue times weren't recorded: retries only");
  lines.push("Only time on the critical path, which delayed runs");
  if (t.estimated) lines.push(`Estimated from the newest ${t.runs} of ${t.window_runs} runs`);
  return lines.join("\n");
}

/** The level cell's tooltip: why this level. */
export function levelTip(d: FleetDag): string {
  const r = d.reliability;
  if (!r) return "";
  return [`${r.label}:`, ...r.reasons.map((x) => x.text)].join("\n");
}
