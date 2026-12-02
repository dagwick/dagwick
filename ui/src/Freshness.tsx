import type { Freshness, NoScheduleReason } from "./types";

const MIN = 60;
const HOUR = 3600;
const DAY = 86400;

/** "daily", "hourly", "every 6 h" … for an expected interval in seconds. */
export function cadence(seconds: number): string {
  const near = (target: number, slack = 0.02) => Math.abs(seconds - target) <= target * slack;
  if (near(MIN)) return "every minute";
  if (near(HOUR)) return "hourly";
  if (near(DAY)) return "daily";
  if (near(7 * DAY)) return "weekly";
  if (seconds >= 28 * DAY && seconds <= 31.5 * DAY) return "monthly"; // cron gaps are 28–31 days
  if (near(365.25 * DAY, 0.01)) return "yearly";
  if (seconds < HOUR) return `every ${Math.round(seconds / MIN)} min`;
  if (seconds < 2 * DAY) return `every ${+(seconds / HOUR).toFixed(1)} h`;
  return `every ${+(seconds / DAY).toFixed(1)} days`;
}

/** "3 days ago" for an age in seconds (same buckets as the Last run tile). */
export function agoSeconds(seconds: number): string {
  const minutes = Math.max(0, Math.round(seconds / 60));
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}

const NO_SCHEDULE: Record<NoScheduleReason, string> = {
  manual: "No schedule: it runs only when triggered, so freshness is not checked.",
  once: "Runs once, so freshness is not checked.",
  continuous: "Runs continuously, so freshness is not checked.",
  assets: "Triggered by assets, not a clock, so freshness is not checked.",
  unsupported: "Custom timetable, so freshness is not checked.",
};

export type FreshnessTone = "pass" | "warn" | "fail" | "note";

/**
 * One sentence on how fresh the data is, plus a tone for colouring it.
 * Reusable by a one-line verdict ("Stale: last success 3 days ago; it runs daily").
 */
export function freshnessText(f: Freshness): { text: string; tone: FreshnessTone } {
  if (!f.scheduled || f.expected_interval_seconds === null) {
    return { text: NO_SCHEDULE[f.no_schedule_reason ?? "unsupported"], tone: "note" };
  }
  const runs = `it runs ${cadence(f.expected_interval_seconds)}`;
  const last = f.age_seconds === null ? "no successful run yet" : `last success ${agoSeconds(f.age_seconds)}`;
  const parts = [f.stale ? `Stale: ${last}; ${runs}.` : `Fresh: ${last}; ${runs}.`];
  if (f.missed_runs) parts.push(`${f.missed_runs} missed ${f.missed_runs === 1 ? "run" : "runs"}.`);
  if (f.is_paused) parts.push("The DAG is paused.");
  const tone: FreshnessTone = f.stale ? "fail" : f.missed_runs || f.is_paused ? "warn" : "pass";
  return { text: parts.join(" "), tone };
}

export function FreshnessLine({ freshness }: { freshness: Freshness }) {
  const { text, tone } = freshnessText(freshness);
  return (
    <p className={`dagwick-health-fresh dagwick-health-fresh--${tone}`} data-testid="dagwick-freshness">
      {text}
    </p>
  );
}
