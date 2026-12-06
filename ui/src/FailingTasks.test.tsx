import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { HealthPanel, failuresText, logPath, streakText } from "./RunHealth";
import type { FailingTask, RunHealth } from "./types";

const NOW = Date.parse("2026-11-26T12:00:00Z");

const task = (over: Partial<FailingTask> = {}): FailingTask => ({
  task_id: "load_orders",
  failed_runs: 5,
  share_pct: 83.3,
  streak_runs: 4,
  last_failed: "2026-11-26T10:00:00Z",
  last_run_id: "scheduled__2026-11-26T00:00:00+00:00",
  last_map_index: null,
  last_try_number: 2,
  ...over,
});

const health = (over: Partial<RunHealth> = {}): RunHealth => ({
  window_days: 30,
  runs: 20,
  succeeded: 14,
  failed: 6,
  success_rate: 70,
  tasks_finished: 100,
  tasks_retried: 3,
  retry_rate: 3,
  median_seconds: 300,
  duration_trend_pct: null,
  last_state: "failed",
  last_end: "2026-11-26T10:00:00Z",
  truncated: false,
  failing_tasks: [task(), task({ task_id: "extract_api", failed_runs: 1, streak_runs: 0, last_failed: "2026-11-20T12:00:00Z" })],
  failing_tasks_total: 2,
  failing_streak: { runs: 4, since: "2026-11-24T12:00:00Z" },
  earlier_median_seconds: null,
  verdict: { kind: "broken", label: "Broken since 24 Nov", text: "the last 4 runs failed in `load_orders`." },
  strip: [],
  ...over,
});

// Airflow hands plugins its router's Link; render it as a plain anchor here.
beforeEach(() => {
  (globalThis as Record<string, unknown>).ReactRouterDOM = {
    Link: ({ to, children }: { to: string; children: ReactNode }) => <a href={to}>{children}</a>,
  };
});
afterEach(() => {
  delete (globalThis as Record<string, unknown>).ReactRouterDOM;
});

const draw = (h: RunHealth) => renderToStaticMarkup(<HealthPanel health={h} dagId="etl daily" now={NOW} />);

describe("logPath", () => {
  it("links to the latest failed try of the task instance", () => {
    expect(logPath("etl daily", task())).toBe(
      "/dags/etl%20daily/runs/scheduled__2026-11-26T00%3A00%3A00%2B00%3A00/tasks/load_orders?try_number=2",
    );
  });

  it("includes the map index of a mapped task", () => {
    expect(logPath("etl", task({ last_map_index: 7, last_try_number: 1 }))).toBe(
      "/dags/etl/runs/scheduled__2026-11-26T00%3A00%3A00%2B00%3A00/tasks/load_orders/mapped/7?try_number=1",
    );
  });

  it("leaves the try out when it is unknown", () => {
    expect(logPath("etl", task({ last_try_number: null }))).not.toContain("try_number");
  });
});

describe("texts", () => {
  it("counts a task's failures out of all failed runs", () => {
    expect(failuresText(task(), 6)).toBe("5 of 6 failures");
    expect(failuresText(task({ failed_runs: 1 }), 1)).toBe("1 of 1 failure");
  });

  it("says since when the DAG is failing", () => {
    expect(streakText({ runs: 4, since: "2026-11-24T12:00:00Z" })).toBe("Failing since 24 Nov, last 4 runs");
    expect(streakText({ runs: 1, since: "2026-11-24T12:00:00Z" })).toBe("Failing since 24 Nov, last run");
    expect(streakText({ runs: 2, since: null })).toBe("Failing: last 2 runs");
  });
});

describe("HealthPanel failing tasks", () => {
  it("lists the culprit tasks with their failures, last failure and log link", () => {
    const html = draw(health());
    expect(html).toContain("Failing since 24 Nov, last 4 runs");
    expect(html).toContain("<code>load_orders</code><span>5 of 6 failures</span>");
    expect(html).toContain("last failed 2 h ago");
    expect(html).toContain('href="/dags/etl%20daily/runs/scheduled__2026-11-26T00%3A00%3A00%2B00%3A00/tasks/load_orders?try_number=2"');
    expect(html).toContain("<code>extract_api</code><span>1 of 6 failures</span>");
    expect(html.indexOf("load_orders")).toBeLessThan(html.indexOf("extract_api"));
  });

  it("says how many more tasks failed beyond the top three", () => {
    expect(draw(health({ failing_tasks_total: 5 }))).toContain("and 3 more tasks");
    expect(draw(health({ failing_tasks_total: 3 }))).toContain("and 1 more task");
  });

  it("shows no streak once the DAG recovered", () => {
    const html = draw(health({ failing_streak: null, last_state: "success" }));
    expect(html).not.toContain("Failing since");
    expect(html).toContain("load_orders");
  });

  it("shows nothing extra when no task failed or there were no runs", () => {
    expect(draw(health({ failing_tasks: [], failing_tasks_total: 0, failing_streak: null }))).not.toContain("dagwick-failing");
    expect(draw(health({ runs: 0 }))).not.toContain("dagwick-failing");
  });

  it("works against an older backend without the failing-task fields", () => {
    const { failing_tasks: _a, failing_tasks_total: _b, failing_streak: _c, ...old } = health();
    expect(draw(old as RunHealth)).not.toContain("dagwick-failing");
  });
});
