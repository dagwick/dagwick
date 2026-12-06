import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it } from "vitest";

import { HealthPanel, RunStrip, VerdictLine, runLabel } from "./RunHealth";
import type { RunHealth, StripRun } from "./types";

const NOW = Date.parse("2026-11-30T12:00:00Z");

// No Airflow router in tests, so links fall back to a plain <a> against the page URL.
beforeAll(() => {
  (globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };
});

const run = (run_id: string, state: string, hoursAgo: number, failed_task: string | null = null): StripRun => ({
  run_id,
  state,
  end: new Date(NOW - hoursAgo * 3600_000).toISOString(),
  failed_task,
});

const RUNS = [run("r1", "success", 50), run("r2", "failed", 26, "load_orders"), run("r3", "success", 2)];

const HEALTH: RunHealth = {
  window_days: 30,
  runs: 3,
  succeeded: 2,
  failed: 1,
  success_rate: 66.7,
  tasks_finished: 9,
  tasks_retried: 0,
  retry_rate: 0,
  median_seconds: 720,
  duration_trend_pct: null,
  earlier_median_seconds: null,
  last_state: "success",
  last_end: RUNS[2].end,
  truncated: false,
  verdict: { kind: "flaky", label: "Flaky", text: "fails about 1 run in 3 in `load_orders`." },
  strip: RUNS,
};

const strip = (runs = RUNS, total = runs.length) =>
  renderToStaticMarkup(<RunStrip runs={runs} total={total} dagId="my dag" now={NOW} />);

describe("run strip", () => {
  it("draws one linked square per run, oldest first", () => {
    const html = strip();
    const ids = [...html.matchAll(/href="([^"]+)"/g)].map((m) => m[1]);
    expect(ids).toEqual([
      "http://airflow.test/dags/my%20dag/runs/r1",
      "http://airflow.test/dags/my%20dag/runs/r2",
      "http://airflow.test/dags/my%20dag/runs/r3",
    ]);
    expect(html).toContain('aria-label="3 runs, oldest to newest"');
  });

  it("says the state in words, not colour alone", () => {
    const html = strip();
    expect(html).toContain('aria-label="r2: failed in load_orders, 26 h ago"');
    expect(html).toContain('title="r2: failed in load_orders, 26 h ago"');
    expect(html).toContain('aria-label="r1: success, 2 days ago"');
  });

  it("uses real links, so every square is reachable with the keyboard", () => {
    const html = strip();
    expect(html.match(/<a /g)).toHaveLength(3);
    expect(html).not.toContain("tabindex");
  });

  it("colours by state", () => {
    const html = strip([...RUNS, run("r4", "upstream_failed", 1)]);
    expect(html.match(/dagwick-run--success/g)).toHaveLength(2);
    expect(html.match(/dagwick-run--failed/g)).toHaveLength(1);
    expect(html.match(/dagwick-run--other/g)).toHaveLength(1);
  });

  it("says when only the newest runs are shown", () => {
    expect(strip(RUNS, 140)).toContain("Last 3 of 140 runs");
  });

  it("draws nothing without runs", () => {
    expect(strip([])).toBe("");
  });

  it("encodes run ids that need it", () => {
    expect(strip([run("manual__2026-11-30T10:00:00+00:00", "success", 2)])).toContain(
      "/runs/manual__2026-11-30T10%3A00%3A00%2B00%3A00",
    );
  });
});

describe("runLabel", () => {
  it("leaves out the time when the run has no end date", () => {
    expect(runLabel({ run_id: "r", state: "success", end: null, failed_task: null })).toBe("r: success");
  });
  it("says failed without a task when none is known", () => {
    expect(runLabel(run("r", "failed", 1), NOW)).toBe("r: failed, 1 h ago");
  });
});

describe("verdict line", () => {
  it.each([
    ["healthy", "pass"],
    ["flaky", "warn"],
    ["slower", "warn"],
    ["stale", "warn"],
    ["failed", "fail"],
    ["broken", "fail"],
    ["not_enough", "muted"],
  ] as const)("%s reads as %s", (kind, tone) => {
    const html = renderToStaticMarkup(<VerdictLine verdict={{ kind, label: "L", text: "t" }} />);
    expect(html).toContain(`dagwick-verdict--${tone}`);
  });

  it("shows task names as code", () => {
    const html = renderToStaticMarkup(<VerdictLine verdict={HEALTH.verdict} />);
    expect(html).toBe(
      '<p class="dagwick-verdict dagwick-verdict--warn"><strong>Flaky:</strong> fails about 1 run in 3 in <code>load_orders</code>.</p>',
    );
  });
});

describe("health panel", () => {
  it("puts the verdict and the strip above the tiles", () => {
    const html = renderToStaticMarkup(<HealthPanel health={HEALTH} dagId="d" now={NOW} />);
    const verdict = html.indexOf("dagwick-verdict");
    const runStrip = html.indexOf("dagwick-strip");
    const tiles = html.indexOf("dagwick-cats");
    expect(verdict).toBeGreaterThan(-1);
    expect(verdict).toBeLessThan(runStrip);
    expect(runStrip).toBeLessThan(tiles);
  });

  it("reads verdict, strip, freshness, tiles, then the failing tasks", () => {
    const freshness = {
      scheduled: true,
      no_schedule_reason: null,
      expected_interval_seconds: 86400,
      last_success: RUNS[2].end,
      age_seconds: 7200,
      stale: false,
      stale_after_seconds: 172800,
      missed_runs: 0,
      missed_since: null,
      is_paused: false,
    };
    const failing_tasks = [
      {
        task_id: "load_orders",
        failed_runs: 1,
        share_pct: 100,
        streak_runs: 0,
        last_failed: RUNS[1].end,
        last_run_id: "r2",
        last_map_index: null,
        last_try_number: 1,
      },
    ];
    const html = renderToStaticMarkup(
      <HealthPanel health={{ ...HEALTH, freshness, failing_tasks, failing_tasks_total: 1 }} dagId="d" now={NOW} />,
    );
    const order = ["dagwick-verdict", "dagwick-strip", "dagwick-health-fresh", "dagwick-cats", "dagwick-failing"].map((c) =>
      html.indexOf(c),
    );
    expect(order.every((at) => at > -1)).toBe(true);
    expect([...order].sort((a, b) => a - b)).toEqual(order);
  });

  it("leaves the strip out without a DAG id to link to", () => {
    const html = renderToStaticMarkup(<HealthPanel health={HEALTH} now={NOW} />);
    expect(html).toContain("dagwick-verdict");
    expect(html).not.toContain("dagwick-strip");
  });

  it("keeps the empty message when there are no runs", () => {
    const html = renderToStaticMarkup(
      <HealthPanel health={{ ...HEALTH, runs: 0, strip: [] }} dagId="d" now={NOW} />,
    );
    expect(html).toContain("No finished runs");
    expect(html).not.toContain("dagwick-verdict");
  });
});
