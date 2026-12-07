import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { CriticalPath as Section, CriticalPathTask as Task } from "../types";
import { CriticalPath, chartRows, describe as describeTask, solidSpans, taskInstancePath } from "./CriticalPath";
// Written by the backend: tests/test_critical_path.py checks they are what it returns.
import five from "./fixtures/critical-path-5.json";
import sixty from "./fixtures/critical-path-60.json";
import { formatDuration, middleTruncate } from "./parts";

const FIVE = five as unknown as Section;
const SIXTY = sixty as unknown as Section;

// No Airflow router in tests, so links fall back to a plain <a> against the page URL.
// Set before the describe blocks below render (they render when collected).
(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const render = (data: Section) => renderToStaticMarkup(<CriticalPath data={data} dagId="my dag" />);
const count = (html: string, re: RegExp) => html.match(re)?.length ?? 0;
const label = (html: string, task: string) => html.match(new RegExp(`aria-label="(${task}: [^"]*)"`))?.[1];

function task(task_id: string, start: number, end: number, extra: Partial<Task> = {}): Task {
  return {
    task_id,
    group: null,
    start,
    end,
    waiting: null,
    failed: [],
    between_tries: [],
    gaps: [],
    tries: 1,
    mapped: null,
    map_index: -1,
    try_number: 1,
    state: "success",
    on_path: false,
    critical: false,
    on_path_pct: 0,
    slack: null,
    setup: false,
    teardown: false,
    ...extra,
  };
}

describe("critical path of a typical run: 5 tasks", () => {
  const html = render(FIVE);

  it("leads with one takeaway line, task names as code", () => {
    expect(html).toContain(
      "<code>enrich_geo</code> is the longest task but off the critical path: optimising it saves 0 s.",
    );
  });

  it("draws every task, the critical ones apart", () => {
    expect(count(html, /class="dagwick-cp-row/g)).toBe(5);
    expect(count(html, /dagwick-cp-row dagwick-cp-row--critical/g)).toBe(4);
    expect(html).not.toContain("<details");
  });

  it("links every bar to its task instance in Airflow", () => {
    const hrefs = [...html.matchAll(/href="([^"]+)"/g)].map((m) => m[1]);
    const run = encodeURIComponent("scheduled__2026-11-30T00:00:00+00:00");
    expect(hrefs).toContain(`http://airflow.test/dags/my%20dag/runs/${run}/tasks/transform_orders`);
    expect(hrefs).toHaveLength(5);
  });

  it("says what each bar means, not by colour alone", () => {
    expect(label(html, "transform_orders")).toBe(
      "transform_orders: 2m 09s, from 1m 11s to 3m 20s, waited 30s before it started, 2 tries, on the critical path in 100 % of runs",
    );
    expect(label(html, "enrich_geo")).toBe("enrich_geo: 2m 20s, from 43s to 3m 03s, waited 2s before it started, 17s of slack");
  });

  it("hatches the waiting, and marks the failed try with a red bar and an amber dot", () => {
    const row = html.slice(html.indexOf('aria-label="transform_orders:'), html.indexOf('aria-label="load:'));
    expect(count(row, /dagwick-cp-wait/g)).toBe(2); // before the first try, and before the retry
    expect(count(row, /class="dagwick-cp-fail"/g)).toBe(1);
    expect(count(row, /class="dagwick-cp-retry"/g)).toBe(1);
    const pattern = html.match(/<pattern id="([^"]+)"/)![1];
    expect(row).toContain(`fill="url(#${pattern})"`);
  });

  it("places bars on the run's own time axis", () => {
    expect(html).toContain("<span>0s</span><span>2m 11s</span><span>4m 22s</span>");
    // load: 203 s to 250 s of a 262 s run
    const load = html.slice(html.indexOf('aria-label="load:'));
    expect(load).toMatch(/class="dagwick-cp-bar dagwick-cp-bar--critical" x="77.48%" width="17.94%"/);
  });

  it("has a legend and a table for screen readers", () => {
    for (const item of ["on critical path", "runs in parallel", "waiting to start", "retried", "failed try"])
      expect(html).toContain(item);
    expect(html).toContain('<table class="dagwick-sr-only">');
    expect(count(html, /<th scope="row">/g)).toBe(5);
    expect(html).toContain("<th scope=\"row\">enrich_geo</th><td>43s</td><td>3m 03s</td><td>2m 20s</td><td>2s</td><td>1</td><td>no, in 0 % of runs</td><td>17s</td>");
  });
});

describe("critical path of a typical run: 60 tasks", () => {
  const html = render(SIXTY);
  const rows = chartRows(SIXTY.tasks);

  it("keeps the critical path, folded by task group, and the 3 longest tasks off it", () => {
    const names = rows.map((r) => (r.kind === "task" ? r.task.task_id : `${r.label} (${r.tasks.length})`));
    expect(names).toHaveLength(9);
    expect(names).toEqual(
      expect.arrayContaining([
        "create_cluster",
        "ingest (8)",
        "transform (10)",
        "publish (8)",
        "delete_cluster",
        "report_backfill",
        "wait_partner",
        "side_13",
        "+ 29 tasks in parallel (29)",
      ]),
    );
    expect(names[names.length - 1]).toBe("+ 29 tasks in parallel (29)");
  });

  it("opens the folded rows to the tasks in them, each still a link", () => {
    expect(count(html, /<details/g)).toBe(4);
    expect(html).toContain("transform · 10 tasks");
    expect(html).toContain("+ 29 tasks in parallel");
    expect(count(html, /<a /g)).toBe(60);
  });

  it("tags setup, teardown and mapped tasks", () => {
    expect(html).toMatch(/create_cluster<\/span><span class="dagwick-cp-tag">setup<\/span>/);
    expect(html).toMatch(/delete_cluster<\/span><span class="dagwick-cp-tag">teardown<\/span>/);
    expect(html).toMatch(/fan_out<\/span><span class="dagwick-cp-tag">×10<\/span>/);
  });

  it("draws deferred time and a sensor's pokes lighter", () => {
    const sensor = html.slice(html.indexOf('aria-label="wait_partner:'));
    expect(sensor.slice(0, 900)).toContain("dagwick-cp-gap");
    expect(label(html, "publish.step_02")).toContain("lighter: deferred, or between sensor pokes");
  });

  it("lists all 60 tasks in the table", () => {
    expect(count(html, /<th scope="row">/g)).toBe(60);
  });
});

describe("which rows the chart draws", () => {
  const critical = (i: number, extra: Partial<Task> = {}) =>
    task(`t${String(i).padStart(2, "0")}`, i * 10, i * 10 + 9, { critical: true, on_path: true, ...extra });

  it("draws everything when it fits", () => {
    const tasks = [critical(0), critical(1), task("side", 0, 5)];
    expect(chartRows(tasks).map((r) => r.kind)).toEqual(["task", "task", "task"]);
  });

  it("folds tasks off the path beyond the 3 longest, and says how many", () => {
    const tasks = [critical(0), ...[1, 2, 3, 4].map((i) => task(`side_${i}`, 0, i))];
    const rows = chartRows(tasks);
    // All start at 0: the path first, then the longest tasks, longest first.
    expect(rows.map((r) => (r.kind === "task" ? r.task.task_id : r.label))).toEqual([
      "t00",
      "side_4",
      "side_3",
      "side_2",
      "+ 1 task in parallel",
    ]);
  });

  it("folds a long path without task groups into runs of tasks", () => {
    const rows = chartRows(Array.from({ length: 40 }, (_, i) => critical(i)));
    expect(rows).toHaveLength(20);
    expect(rows[0]).toMatchObject({ kind: "fold", label: "t00 … t01", critical: true });
  });

  it("draws a task as critical when it is on the path in half the runs, even off this one", () => {
    const often = task("often", 0, 9, { critical: true, on_path_pct: 75 });
    expect(describeTask(often)).toContain("on the critical path in 75 % of runs, not in this one");
    const rare = task("rare", 0, 9, { slack: 80, on_path_pct: 10 });
    expect(describeTask(rare)).toEqual(["9s, from 0s to 9s", "1m 20s of slack", "on the critical path in 10 % of runs"]);
  });
});

describe("parts", () => {
  it("writes durations as 39s, 5m 20s and 1h 05m", () => {
    expect([0, 39.4, 59.6, 320, 3900].map(formatDuration)).toEqual(["0s", "39s", "1m 00s", "5m 20s", "1h 05m"]);
  });

  it("cuts long task ids in the middle", () => {
    const id = "transform_orders_group.enrich_with_geography_v2";
    const cut = middleTruncate(id, 21);
    expect(cut).toBe("transform_…ography_v2");
    expect(cut).toHaveLength(21);
    expect(middleTruncate("load")).toBe("load");
  });

  it("links a mapped task to the instance that held the run up", () => {
    const split = task("split/part", 0, 1, { map_index: 4 });
    expect(taskInstancePath("d", "r 1", split)).toBe("/dags/d/runs/r%201/tasks/split%2Fpart/mapped/4");
  });

  it("draws the time spent deferred lighter than the rest of the bar", () => {
    expect(solidSpans(0, 60, [[10, 40]])).toEqual([
      [0, 10],
      [40, 60],
    ]);
    expect(solidSpans(0, 60, [[0, 60]])).toEqual([]);
    expect(solidSpans(5, 5, [])).toEqual([[5, 5]]);
  });

  it("draws nothing without a run to show", () => {
    expect(render({ ...FIVE, run_id: null, tasks: [], reason: "no_successful_runs" })).toBe("");
  });
});
