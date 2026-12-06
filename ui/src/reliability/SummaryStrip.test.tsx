import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { ReliabilityLevel, ReliabilityLevelName, ReliabilitySummary, ReliabilityWindow, TimeLost } from "../types";
import { SummaryStrip, every, lastRunText, lostLines, sinceLastFailure, span, successCount } from "./SummaryStrip";

// No Airflow router in tests, so links fall back to a plain <a> against the page URL.
(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const NOW = "2026-12-01T12:00:00+00:00";
const hoursAgo = (h: number) => new Date(Date.parse(NOW) - h * 3600_000).toISOString();
const NOW_MS = Date.parse(NOW);

const LABELS: Record<ReliabilityLevelName, string> = {
  not_enough_runs: "Not enough runs",
  unreliable: "Unreliable",
  at_risk: "At risk",
  reliable: "Reliable",
};

function level(name: ReliabilityLevelName, reasons: string[] = ["a reason"]): ReliabilityLevel {
  return {
    level: name,
    label: LABELS[name],
    reasons: reasons.map((text, i) => ({ code: `code_${i}`, text })),
    thresholds: { reliable_success: 98, unreliable_success: 90, reliable_retry_rate: 2, quiet_days: 7, min_runs: 5 },
    reason: name === "not_enough_runs" ? "not_enough_runs" : null,
  };
}

function summary(extra: Partial<ReliabilitySummary> = {}): ReliabilitySummary {
  return {
    runs: 30,
    succeeded: 28,
    failed: 2,
    success_rate: 93.3,
    tasks_finished: 300,
    tasks_retried: 3,
    retry_rate: 1,
    last_run: { run_id: "scheduled__2026-12-01", state: "success", end: hoursAgo(2) },
    last_failure: { run_id: "r9", state: "failed", end: hoursAgo(5 * 24) },
    last_success: { run_id: "scheduled__2026-12-01", state: "success", end: hoursAgo(2) },
    quiet_days: 7,
    failed_recently: 1,
    freshness: { scheduled: true, no_schedule_reason: null, expected_interval_seconds: 86400, stale: false },
    reason: null,
    ...extra,
  };
}

const WINDOW: ReliabilityWindow = { days: 30, runs: 30, detail_runs: 30, truncated: false, generated_at: NOW };

const LOST: TimeLost = {
  seconds: 754,
  estimated: false,
  share_pct: 6.2,
  breakdown: { retries: 500, queue: 200, scheduling: 54 },
  top_tasks: [{ task_id: "load_warehouse", seconds: 400, retries: 400, queue: 0, scheduling: 0 }],
  reason: null,
};

type Props = Parameters<typeof SummaryStrip>[0];
const render = (props: Partial<Props> = {}) =>
  renderToStaticMarkup(
    <SummaryStrip level={level("reliable")} summary={summary()} window={WINDOW} timeLost={LOST} dagId="my dag" {...props} />,
  );
const lit = (html: string) => html.match(/dagwick-rl-step--(\w+) dagwick-rl-step--on/g) ?? [];

describe("the reliability level", () => {
  it.each([
    ["reliable", "pass"],
    ["at_risk", "warn"],
    ["unreliable", "fail"],
  ] as const)("%s lights its own step in its colour and writes the level out", (name, tone) => {
    const html = render({ level: level(name, ["98% of runs succeeded"]) });
    expect(lit(html)).toEqual([`dagwick-rl-step--${tone} dagwick-rl-step--on`]);
    expect(html).toContain(`dagwick-rl-level-text dagwick-rl--${tone}">${LABELS[name]}<`);
    expect(html).toContain(`Why ${LABELS[name].toLowerCase()}?`);
    expect(html).toContain("98% of runs succeeded");
  });

  it("not enough runs lights no step and stays grey", () => {
    const html = render({ level: level("not_enough_runs", ["3 finished runs in 30 days; 5 needed"]) });
    expect(lit(html)).toEqual([]);
    expect(html).toContain('dagwick-rl-level-text dagwick-rl--muted">Not enough runs<');
    expect(html).toContain("Why no level?");
    expect(html).toContain("3 finished runs in 30 days; 5 needed");
  });

  it("every reason is in the tooltip, which screen readers reach too", () => {
    const html = render({ level: level("at_risk", ["1 failed run in the last 7 days", "3.9% of tasks retried"]) });
    expect(html).toContain("1 failed run in the last 7 days");
    expect(html).toContain("3.9% of tasks retried");
    const id = html.match(/aria-describedby="([^"]+)"/)?.[1];
    expect(id).toBeTruthy();
    expect(html).toContain(`role="tooltip" id="${id}"`);
  });

  it("says it is not part of the score", () => {
    expect(render()).toContain("last 30 days · not part of the score");
  });
});

describe("the metrics", () => {
  it("shows the success rate with its counts, + when the window was cut", () => {
    expect(render()).toContain("93.3%");
    expect(successCount(summary(), WINDOW)).toBe("28/30");
    expect(successCount(summary({ succeeded: 490, failed: 10 }), { ...WINDOW, truncated: true })).toBe("490/500+");
  });

  it("colours the retry rate amber from the threshold up", () => {
    expect(render({ summary: summary({ retry_rate: 1.9 }) })).toContain('<span class="dagwick-rl-value">1.9%');
    expect(render({ summary: summary({ retry_rate: 2 }) })).toContain('dagwick-rl-value dagwick-rl--warn">2%');
  });

  it("writes the time since the last failure, red within the quiet days, green with none", () => {
    expect(sinceLastFailure(summary(), WINDOW, NOW_MS)).toEqual({ text: "5 days", tone: "fail" });
    const old = summary({ last_failure: { run_id: "r", state: "failed", end: hoursAgo(10 * 24) } });
    expect(sinceLastFailure(old, WINDOW, NOW_MS)).toEqual({ text: "10 days", tone: null });
    expect(sinceLastFailure(summary({ last_failure: null }), WINDOW, NOW_MS)).toEqual({
      text: "none in 30 days",
      tone: "pass",
    });
    expect(render({ summary: summary({ last_failure: null }) })).toContain(
      'dagwick-rl-value dagwick-rl--pass">none in 30 days',
    );
  });

  it("shows the time lost, amber above 5% of run time, split in the tooltip", () => {
    const html = render();
    expect(html).toContain("12m 34s");
    expect(html).toContain("dagwick-rl-value dagwick-rl--warn");
    expect(lostLines(LOST)).toEqual([
      "Retries 8m 20s",
      "Queue 3m 20s",
      "Scheduling 54s",
      "Most: load_warehouse (6m 40s)",
      "6.2% of total run time",
    ]);
    expect(render({ timeLost: { ...LOST, share_pct: 5 } })).not.toContain("dagwick-rl--warn");
  });

  it("says retries only when queue times weren't recorded", () => {
    const lost: TimeLost = { ...LOST, estimated: true, breakdown: { retries: 60, queue: null, scheduling: null }, reason: "no_queue_times" };
    expect(lostLines(lost)).toContain("Queue times weren't recorded: retries only");
    expect(lostLines(lost).some((l) => /^Queue \d/.test(l))).toBe(false);
    expect(render({ timeLost: lost })).toContain("~12m 34s");
  });

  it("shows the time lost as unavailable rather than a made-up number", () => {
    for (const timeLost of [undefined, null, { ...LOST, seconds: null, reason: "no_critical_path" as const }]) {
      const html = render({ timeLost });
      expect(html).toContain("unavailable");
      expect(html).not.toContain("12m 34s");
    }
  });
});

describe("the last run", () => {
  it("links to the run in Airflow with its state", () => {
    const html = render();
    expect(html).toContain('href="http://airflow.test/dags/my%20dag/runs/scheduled__2026-12-01"');
    expect(html).toContain('aria-label="success">✓');
    expect(html).toContain("2 h ago");
    const failed = render({ summary: summary({ last_run: { run_id: "r1", state: "failed", end: hoursAgo(1) } }) });
    expect(failed).toContain('dagwick-rl-state dagwick-rl--fail" aria-label="failed">✕');
  });

  it("says stale with the last success and the schedule", () => {
    const stale = summary({
      last_success: { run_id: "r3", state: "success", end: hoursAgo(72) },
      freshness: { scheduled: true, no_schedule_reason: null, expected_interval_seconds: 86400, stale: true },
    });
    expect(lastRunText(stale, WINDOW, NOW_MS)).toBe("Stale · last success 3 days ago, runs daily");
    expect(render({ summary: stale })).toContain('dagwick-rl-value dagwick-rl--fail"');
    expect(lastRunText(summary({ ...stale, last_success: null }), WINDOW, NOW_MS)).toBe(
      "Stale · no success in 30 days, runs daily",
    );
  });

  it("makes no staleness claim without a schedule", () => {
    const manual = summary({
      freshness: { scheduled: false, no_schedule_reason: "manual", expected_interval_seconds: null, stale: false },
    });
    const html = render({ summary: manual });
    expect(html).toContain("no schedule");
    expect(html).not.toContain("Stale");
  });

  it("without runs, says so", () => {
    const empty = summary({ runs: 0, succeeded: 0, failed: 0, success_rate: null, last_run: null, last_failure: null });
    const html = render({ summary: empty, level: level("not_enough_runs") });
    expect(html).toContain("none in 30 days");
    expect(html).toContain("—");
  });
});

describe("words", () => {
  it.each([
    [5 * 60_000, "5 min"],
    [2 * 3600_000, "2 h"],
    [47 * 3600_000, "47 h"],
    [24 * 3 * 3600_000, "3 days"],
  ])("span(%d) is %s", (ms, text) => expect(span(ms)).toBe(text));

  it.each([
    [900, "every 15 min"],
    [3600, "hourly"],
    [6 * 3600, "every 6 h"],
    [86400, "daily"],
    [7 * 86400, "weekly"],
    [30 * 86400, "every 30 days"],
  ])("every(%d) is %s", (seconds, text) => expect(every(seconds)).toBe(text));
});
