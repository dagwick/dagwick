import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { RetryOutcomes as Section, RetryTask } from "../types";
import {
  MAX_MARKS,
  RetryOutcomes,
  TOP_ROWS,
  describe as describeTask,
  flakyRunsText,
  logPath,
  outcomeText,
  shownMarks,
} from "./RetryOutcomes";

// No Airflow router in tests, so links fall back to a plain <a> against the page URL.
(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

function task(task_id: string, outcomes: ("recovered" | "exhausted")[], extra: Partial<RetryTask> = {}): RetryTask {
  const exhausted = outcomes.filter((o) => o === "exhausted").length;
  return {
    task_id,
    pattern: exhausted ? "failing" : "flaky",
    retried: outcomes.length,
    recovered: outcomes.length - exhausted,
    exhausted,
    retried_runs: outcomes.length,
    runs: 30,
    mapped: null,
    overhead_seconds: 220,
    marks: outcomes.slice(-MAX_MARKS).map((outcome, i) => ({ outcome, run_id: `r${i}`, map_index: -1 })),
    latest: { run_id: "scheduled__2026-12-01", map_index: -1, try_number: 2 },
    ...extra,
  };
}

const section = (tasks: RetryTask[], flaky_runs: Section["flaky_runs"] = null): Section => ({
  tasks,
  flaky_runs,
  reason: null,
});
const render = (data: Section, expanded = false) =>
  renderToStaticMarkup(<RetryOutcomes data={data} dagId="my dag" expanded={expanded} />);
const count = (html: string, re: RegExp) => html.match(re)?.length ?? 0;

describe("RetryOutcomes", () => {
  it("draws nothing without runs", () => {
    expect(render({ tasks: [], flaky_runs: null, reason: "no_runs" })).toBe("");
  });

  it("says so, in green, when no task retried", () => {
    const html = render(section([]));
    expect(html).toContain('class="dagwick-ro-empty"');
    expect(html).toContain("No task needed a retry in 30 days");
    expect(html).not.toContain("<table");
  });

  it("draws a dot per recovery and a square per exhausted retry, newest on the right", () => {
    const html = render(section([task("load", ["recovered", "exhausted", "recovered"])]));
    const row = html.slice(html.indexOf("<tbody>"), html.indexOf("</tbody>"));
    expect(count(row, /<circle[^>]*dagwick-ro-mark--recovered/g)).toBe(2);
    expect(count(row, /<rect[^>]*dagwick-ro-mark--exhausted/g)).toBe(1);
    expect(row.indexOf("<rect")).toBeGreaterThan(row.indexOf("<circle"));
  });

  it("tags the pattern and colours the outcome", () => {
    const html = render(
      section([
        task("a", ["exhausted", "recovered"]),
        task("b", ["recovered"]),
        task("c", ["recovered"], { pattern: "occasional" }),
      ]),
    );
    expect(html).toContain('dagwick-ro-tag--failing">Failing<');
    expect(html).toContain('dagwick-ro-tag--flaky">Flaky<');
    expect(html).toContain('dagwick-ro-tag--occasional">Occasional<');
    expect(html).toContain('dagwick-ro-outcome--exhausted">1 of 2 exhausted<');
    expect(html).toContain('dagwick-ro-outcome--recovered">1 of 1 recovered<');
    expect(html).toContain("<strong>3m 40s</strong> of run time");
  });

  it("links each task to the log of its newest retried try", () => {
    const mapped = task("fan.out", ["recovered"], { latest: { run_id: "r 1", map_index: 3, try_number: 4 } });
    expect(logPath("my dag", mapped)).toBe("/dags/my%20dag/runs/r%201/tasks/fan.out/mapped/3?try_number=4");
    expect(logPath("d", task("t", ["recovered"]))).toBe("/dags/d/runs/scheduled__2026-12-01/tasks/t?try_number=2");
    const html = render(section([mapped]));
    expect(html).toContain('href="http://airflow.test/dags/my%20dag/runs/r%201/tasks/fan.out/mapped/3?try_number=4"');
  });

  it("shows the top five and '+ N more'", () => {
    const tasks = Array.from({ length: 8 }, (_, i) => task(`t${i}`, ["recovered"]));
    const html = render(section(tasks));
    expect(count(html, /<th scope="row"/g)).toBe(TOP_ROWS);
    expect(html).toContain("+ 3 more");
    const open = render(section(tasks), true);
    expect(count(open, /<th scope="row"/g)).toBe(8);
    expect(open).not.toContain("more</button>");
    expect(render(section(tasks.slice(0, TOP_ROWS)))).not.toContain("dagwick-ro-more");
  });

  it("draws the last 20 marks and '+N' for older ones", () => {
    const many = task("load", Array<"recovered">(27).fill("recovered"));
    expect(shownMarks(many)).toMatchObject({ more: 7 });
    expect(shownMarks(many).marks).toHaveLength(MAX_MARKS);
    const html = render(section([many]));
    expect(count(html, /dagwick-ro-mark--recovered/g)).toBe(MAX_MARKS + 1); // + the legend's
    expect(html).toContain('dagwick-ro-more-marks">+7<');
    expect(shownMarks(task("x", Array<"recovered">(20).fill("recovered"))).more).toBe(0);
  });

  it("puts runs and mapped instances in the tooltip", () => {
    const t = task("fan", ["recovered", "recovered"], { retried_runs: 1, runs: 9, mapped: 12 });
    expect(describeTask(t)).toEqual(["retried in 1 of 9 runs", "×12 mapped", "2 recovered on retry, 0 retries exhausted"]);
    expect(render(section([t]))).toContain('title="retried in 1 of 9 runs · ×12 mapped');
  });

  it("has a legend", () => {
    const html = render(section([task("a", ["recovered"])]));
    expect(html).toContain("recovered on retry");
    expect(html).toContain("retries exhausted");
  });

  it("counts flaky runs only when there are some", () => {
    expect(flakyRunsText(section([], { recovered: 2, failed: 5 }))).toBe(
      "2 failed runs recovered on the next run without a code change.",
    );
    expect(flakyRunsText(section([], { recovered: 1, failed: 1 }))).toMatch(/^1 failed run recovered/);
    expect(flakyRunsText(section([], { recovered: 0, failed: 3 }))).toBeNull();
    expect(flakyRunsText(section([], null))).toBeNull();
    expect(render(section([], { recovered: 2, failed: 2 }))).toContain("dagwick-ro-footer");
  });

  it("writes outcomes as counts", () => {
    expect(outcomeText(task("a", Array<"recovered">(9).fill("recovered")))).toBe("9 of 9 recovered");
    expect(outcomeText(task("a", ["recovered", "exhausted", "recovered", "exhausted"]))).toBe("2 of 4 exhausted");
  });
});
