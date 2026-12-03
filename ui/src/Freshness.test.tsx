import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { agoSeconds, cadence, freshnessText } from "./Freshness";
import { HealthPanel } from "./RunHealth";
import type { Freshness, NoScheduleReason, RunHealth } from "./types";

const DAY = 86400;

const fresh = (over: Partial<Freshness> = {}): Freshness => ({
  scheduled: true,
  no_schedule_reason: null,
  expected_interval_seconds: DAY,
  last_success: "2026-11-09T01:00:00+00:00",
  age_seconds: 11 * 3600,
  stale: false,
  stale_after_seconds: 2 * DAY,
  missed_runs: 0,
  missed_since: "2026-10-10T12:00:00+00:00",
  is_paused: false,
  ...over,
});

describe("cadence", () => {
  it.each([
    [60, "every minute"],
    [300, "every 5 min"],
    [3600, "hourly"],
    [6 * 3600, "every 6 h"],
    [DAY, "daily"],
    [3 * DAY, "every 3 days"],
    [7 * DAY, "weekly"],
    [30.44 * DAY, "monthly"],
    [28 * DAY, "monthly"],
    [365 * DAY, "yearly"],
  ])("%s seconds is %s", (seconds, text) => {
    expect(cadence(seconds)).toBe(text);
  });
});

describe("agoSeconds", () => {
  it.each([
    [-5, "0 min ago"],
    [1800, "30 min ago"],
    [6 * 3600, "6 h ago"],
    [3 * DAY, "3 days ago"],
  ])("%s seconds is %s", (seconds, text) => {
    expect(agoSeconds(seconds)).toBe(text);
  });
});

describe("freshnessText", () => {
  it("is fresh when the last success is recent", () => {
    expect(freshnessText(fresh())).toEqual({ text: "Fresh: last success 11 h ago; it runs daily.", tone: "pass" });
  });

  it("is stale with missed runs", () => {
    expect(freshnessText(fresh({ stale: true, age_seconds: 3 * DAY, missed_runs: 3 }))).toEqual({
      text: "Stale: last success 3 days ago; it runs daily. 3 missed runs.",
      tone: "fail",
    });
  });

  it("warns about a single missed run while still fresh", () => {
    expect(freshnessText(fresh({ missed_runs: 1 }))).toEqual({
      text: "Fresh: last success 11 h ago; it runs daily. 1 missed run.",
      tone: "warn",
    });
  });

  it("says when the DAG is paused", () => {
    const { text, tone } = freshnessText(fresh({ stale: true, age_seconds: 5 * DAY, missed_runs: 4, is_paused: true }));
    expect(text).toBe("Stale: last success 5 days ago; it runs daily. 4 missed runs. The DAG is paused.");
    expect(tone).toBe("fail");
    expect(freshnessText(fresh({ is_paused: true })).tone).toBe("warn");
  });

  it("handles a DAG that never succeeded", () => {
    const f = fresh({ stale: true, age_seconds: null, last_success: null, missed_runs: 29 });
    expect(freshnessText(f).text).toBe("Stale: no successful run yet; it runs daily. 29 missed runs.");
  });

  it.each<[NoScheduleReason, string]>([
    ["manual", "No schedule: it runs only when triggered"],
    ["once", "Runs once"],
    ["continuous", "Runs continuously"],
    ["assets", "Triggered by assets"],
    ["unsupported", "Custom timetable"],
  ])("gives a note, not an alarm, for %s", (reason, start) => {
    const f = fresh({
      scheduled: false,
      no_schedule_reason: reason,
      expected_interval_seconds: null,
      stale: false,
      missed_runs: null,
    });
    const { text, tone } = freshnessText(f);
    expect(text.startsWith(start)).toBe(true);
    expect(text).toContain("freshness is not checked");
    expect(tone).toBe("note");
  });
});

const health = (over: Partial<RunHealth> = {}): RunHealth => ({
  window_days: 30,
  runs: 10,
  succeeded: 10,
  failed: 0,
  success_rate: 100,
  tasks_finished: 20,
  tasks_retried: 0,
  retry_rate: 0,
  median_seconds: 60,
  duration_trend_pct: null,
  last_state: "success",
  last_end: "2026-11-09T01:00:00+00:00",
  truncated: false,
  earlier_median_seconds: null,
  verdict: { kind: "healthy", label: "Healthy", text: "10 of 10 runs succeeded." },
  strip: [],
  ...over,
});

describe("Run health panel", () => {
  it("shows the freshness line", () => {
    const html = renderToStaticMarkup(<HealthPanel dagId="d" health={health({ freshness: fresh({ stale: true, age_seconds: 3 * DAY }) })} />);
    expect(html).toContain("dagwick-health-fresh--fail");
    expect(html).toContain("Stale: last success 3 days ago; it runs daily.");
  });

  it("shows staleness even when no run finished in the window", () => {
    const html = renderToStaticMarkup(
      <HealthPanel dagId="d" health={health({ runs: 0, freshness: fresh({ stale: true, age_seconds: 40 * DAY, missed_runs: 29 }) })} />,
    );
    expect(html).toContain("Stale: last success 40 days ago");
    expect(html).toContain("No finished runs");
  });

  it("leaves the line out when the server did not send freshness", () => {
    expect(renderToStaticMarkup(<HealthPanel dagId="d" health={health()} />)).not.toContain("dagwick-health-fresh");
    expect(renderToStaticMarkup(<HealthPanel dagId="d" health={health({ freshness: null })} />)).not.toContain(
      "dagwick-health-fresh",
    );
  });
});
