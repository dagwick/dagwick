import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { HealthPanel, RunStrip, flakyLogPath, flakyRunsText, retriedText, runLabel } from "./RunHealth";
import type { FlakyTask, RunHealth, StripRun } from "./types";

const NOW = Date.parse("2026-11-26T12:00:00Z");

const task = (over: Partial<FlakyTask> = {}): FlakyTask => ({
  task_id: "call_api",
  retried_runs: 9,
  share_pct: 30,
  last_retried: "2026-11-26T10:00:00Z",
  last_run_id: "scheduled__2026-11-26T00:00:00+00:00",
  last_map_index: null,
  failed_try_number: 1,
  ...over,
});

const health = (over: Partial<RunHealth> = {}): RunHealth => ({
  window_days: 30,
  runs: 30,
  succeeded: 30,
  failed: 0,
  success_rate: 100,
  tasks_finished: 300,
  tasks_retried: 12,
  retry_rate: 4,
  median_seconds: 300,
  duration_trend_pct: null,
  last_state: "success",
  last_end: "2026-11-26T10:00:00Z",
  truncated: false,
  failing_tasks: [],
  failing_tasks_total: 0,
  failing_streak: null,
  flaky_tasks: [task(), task({ task_id: "load", retried_runs: 2, last_retried: "2026-11-20T12:00:00Z" })],
  flaky_tasks_total: 2,
  flaky_runs: 0,
  earlier_median_seconds: null,
  verdict: { kind: "healthy", label: "Healthy", text: "30 of 30 runs succeeded." },
  strip: [],
  ...over,
});

beforeEach(() => {
  (globalThis as Record<string, unknown>).ReactRouterDOM = {
    Link: ({ to, className, children }: { to: string; className?: string; children: ReactNode }) => (
      <a href={to} className={className}>
        {children}
      </a>
    ),
  };
});
afterEach(() => {
  delete (globalThis as Record<string, unknown>).ReactRouterDOM;
});

const draw = (h: RunHealth) => renderToStaticMarkup(<HealthPanel health={h} dagId="etl daily" now={NOW} />);

describe("flakyLogPath", () => {
  it("links to the failed try before the success", () => {
    expect(flakyLogPath("etl daily", task())).toBe(
      "/dags/etl%20daily/runs/scheduled__2026-11-26T00%3A00%3A00%2B00%3A00/tasks/call_api?try_number=1",
    );
  });

  it("includes the map index of a mapped task and leaves out an unknown try", () => {
    expect(flakyLogPath("etl", task({ last_map_index: 3, failed_try_number: 2 }))).toContain("/tasks/call_api/mapped/3?try_number=2");
    expect(flakyLogPath("etl", task({ failed_try_number: null }))).not.toContain("try_number");
  });
});

describe("texts", () => {
  it("says in how many runs a task needed a retry", () => {
    expect(retriedText(task(), 30)).toBe("needed a retry in 9 of 30 runs");
    expect(retriedText(task({ retried_runs: 1 }), 1)).toBe("needed a retry in 1 of 1 run");
  });

  it("calls failed runs that passed next time flaky, not broken", () => {
    expect(flakyRunsText(1)).toBe("1 failed run passed on the next run with the same code: a flaky run, not a broken one");
    expect(flakyRunsText(3)).toContain("3 failed runs passed");
  });
});

describe("HealthPanel flaky tasks", () => {
  it("lists flaky tasks with their retried runs, last retry and the failed try's log", () => {
    const html = draw(health());
    expect(html).toContain("Flaky: only succeed after a retry");
    expect(html).toContain("<code>call_api</code><span>needed a retry in 9 of 30 runs</span>");
    expect(html).toContain("last 2 h ago");
    expect(html).toContain(
      'href="/dags/etl%20daily/runs/scheduled__2026-11-26T00%3A00%3A00%2B00%3A00/tasks/call_api?try_number=1"',
    );
    expect(html.indexOf("call_api")).toBeLessThan(html.indexOf("<code>load</code>"));
  });

  it("says how many more tasks were flaky beyond the top three", () => {
    expect(draw(health({ flaky_tasks_total: 4 }))).toContain("and 2 more tasks");
  });

  it("shows flaky runs even without flaky tasks", () => {
    const html = draw(health({ flaky_tasks: [], flaky_tasks_total: 0, flaky_runs: 2 }));
    expect(html).toContain("2 failed runs passed on the next run with the same code");
  });

  it("shows nothing when nothing was flaky, there were no runs, or the backend is older", () => {
    expect(draw(health({ flaky_tasks: [], flaky_tasks_total: 0, flaky_runs: 0 }))).not.toContain("dagwick-flaky");
    expect(draw(health({ runs: 0 }))).not.toContain("dagwick-flaky");
    const { flaky_tasks: _a, flaky_tasks_total: _b, flaky_runs: _c, ...old } = health();
    expect(draw(old as RunHealth)).not.toContain("dagwick-flaky");
  });
});

describe("flaky runs in the strip", () => {
  const flaky: StripRun = { run_id: "r", state: "failed", end: null, failed_task: "call_api", flaky: true };

  it("labels a flaky run as flaky, not just failed", () => {
    expect(runLabel(flaky)).toBe("r: flaky run, failed in call_api; the next run passed with the same code");
    expect(runLabel({ ...flaky, flaky: false })).toBe("r: failed in call_api");
  });

  it("gives a flaky run its own square", () => {
    const html = renderToStaticMarkup(<RunStrip runs={[flaky]} total={1} dagId="etl" />);
    expect(html).toContain("dagwick-run--flaky");
  });
});
