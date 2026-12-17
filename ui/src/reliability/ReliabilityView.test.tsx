import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { Reliability } from "../types";
// Written by the backend: tests/test_reliability_panel.py checks it is what it returns.
import panel from "./fixtures/reliability-panel.json";
import { ReliabilityPanel, ReliabilityView, hasCriticalPath, hasRetryOutcomes } from "./ReliabilityView";

// No Airflow router in tests, so links fall back to a plain <a> against the page URL.
(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const FULL = panel as unknown as Reliability;

/** The fixture with some sections replaced. */
function variant(over: { [K in keyof Reliability]?: Partial<Reliability[K]> }): Reliability {
  const copy = structuredClone(FULL);
  for (const [key, value] of Object.entries(over)) Object.assign(copy[key as keyof Reliability], value);
  return copy;
}

const draw = (data: Reliability | undefined, error?: string) =>
  renderToStaticMarkup(<ReliabilityPanel data={data} error={error} dagId="etl daily" />);
const count = (html: string, re: RegExp) => html.match(re)?.length ?? 0;
const before = (html: string, a: string, b: string) => html.indexOf(a) >= 0 && html.indexOf(a) < html.indexOf(b);

const NOT_ENOUGH = {
  level: "not_enough_runs" as const,
  label: "Not enough runs",
  reasons: [{ code: "not_enough_runs", text: "3 finished runs in 30 days; 5 needed" }],
  reason: "not_enough_runs" as const,
};

describe("the Run reliability panel with every section", () => {
  const html = draw(FULL);

  it("is titled once, and says it is not part of the score", () => {
    expect(count(html, /<h3 class="dagwick-rv-name">Run reliability<\/h3>/g)).toBe(1);
    expect(html).toContain("last 30 days · not part of the score");
    expect(html).toContain('aria-label="Run reliability"');
  });

  it("draws the summary strip, then the critical path, then retry outcomes", () => {
    expect(before(html, "dagwick-rl-strip", 'aria-label="Critical path"')).toBe(true);
    expect(before(html, 'aria-label="Critical path"', 'aria-label="Retry outcomes"')).toBe(true);
    expect(html).toContain('dagwick-rl-level-text dagwick-rl--warn">At risk<');
  });

  it("gives each section a 13 px title with its subtitle", () => {
    const heads = [...html.matchAll(/<h4 class="dagwick-rv-title">([^<]+)<\/h4><span class="dagwick-rv-sub">([^<]+)</g)];
    expect(heads.map((m) => [m[1], m[2]])).toEqual([
      ["Critical path", "tasks that determine run duration · typical run"],
      ["Duration drift", "what changed the typical run"],
      ["Retry outcomes", "did retrying recover the task?"],
    ]);
  });

  it("puts the critical path beside duration drift in the two-column row", () => {
    const row = html.slice(html.indexOf('class="dagwick-rv-cols"'), html.indexOf('<div class="dagwick-rv-card"><section class="dagwick-ro"'));
    expect(count(row, /class="dagwick-rv-card/g)).toBe(2);
    expect(before(row, "dagwick-rv-path", "dagwick-rv-drift")).toBe(true);
    // The fixture's runs barely changed: one green line instead of the chart.
    expect(FULL.drift.stable).toBe(true);
    expect(row).toContain('<p class="dagwick-drift-stable">Stable · typical run 4m 24s, ±2 % vs the older 5 runs</p>');
  });

  it("lets a drift row highlight its task in the critical path", () => {
    const drift = {
      ...FULL.drift,
      stable: false,
      takeaway: null,
      rows: [{ kind: "task" as const, task_id: "transform_orders", seconds: -5.5, prior_seconds: 105, recent_seconds: 99.5 }],
    };
    const html = draw(variant({ drift }));
    expect(html).toContain('class="dagwick-drift-pick" aria-pressed="false" title="Highlight transform_orders in the critical path"');
  });

  it("puts each section in its own card and leaves no empty box", () => {
    expect(count(html, /class="dagwick-rv-card/g)).toBe(3);
    expect(html).not.toMatch(/<div class="dagwick-rv-card[^"]*"><\/div>/);
  });

  it("summarises the chart for screen readers and keeps its table", () => {
    expect(html).toContain(
      'role="group" aria-label="Critical path of run scheduled__run_5: 4 of 5 tasks on the path, the run took 4m 27s"',
    );
    expect(html).toContain('<table class="dagwick-sr-only">');
  });

  it("names the flaky and failing tasks, failing first", () => {
    expect(before(html, "dagwick-ro-tag--failing", "dagwick-ro-tag--flaky")).toBe(true);
  });

  it("adds no paused note to a DAG that isn't paused", () => {
    expect(html).not.toContain("dagwick-rv-paused");
  });
});

describe("Run reliability states", () => {
  it("shows skeleton blocks while loading, the size of each section", () => {
    const html = draw(undefined);
    expect(html).toContain('aria-busy="true"');
    expect(html).toContain("Loading run reliability…");
    expect(count(html, /dagwick-rv-skel dagwick-rv-skel--/g)).toBe(3);
    expect(html).toContain("last 30 days · not part of the score");
  });

  it("hides the whole panel when the response failed", () => {
    expect(draw(undefined, "HTTP 500")).toBe("");
    expect(draw(FULL, "HTTP 500")).toBe("");
  });

  it("says one line for a DAG without finished runs: no strip, no empty boxes", () => {
    const html = draw(
      variant({
        window: { runs: 0, detail_runs: 0 },
        level: NOT_ENOUGH,
        summary: { runs: 0, reason: "no_runs" },
        critical_path: { reason: "no_successful_runs", run_id: null },
        retries: { tasks: [], reason: "no_runs" },
      }),
    );
    expect(html).toContain('<p class="dagwick-rv-line">No finished runs in the last 30 days.</p>');
    expect(html).not.toContain("dagwick-rl-strip");
    expect(html).not.toContain("dagwick-rv-card");
    expect(html).not.toContain("dagwick-rv-paused");
  });

  it("shows the strip and one line below the minimum runs, the sections hidden", () => {
    const html = draw(variant({ window: { runs: 3 }, level: NOT_ENOUGH }));
    expect(html).toContain('dagwick-rl-level-text dagwick-rl--muted">Not enough runs<');
    expect(html).toContain("Run reliability appears after 10 finished runs.");
    expect(html).not.toContain("dagwick-rv-card");
    expect(html).not.toContain("dagwick-rv-cols");
  });

  it("uses the configured minimum in that line", () => {
    const thresholds = { ...FULL.level.thresholds, min_runs: 12 };
    const html = draw(variant({ window: { runs: 8 }, level: { ...NOT_ENOUGH, thresholds } }));
    expect(html).toContain("Run reliability appears after 12 finished runs.");
  });

  it("notes a paused DAG above the strip, muted", () => {
    const html = draw(variant({ window: { paused: true } }));
    expect(html).toContain('<p class="dagwick-rv-paused" role="note">Paused · numbers cover runs before it was paused</p>');
    expect(before(html, "dagwick-rv-paused", "dagwick-rl-strip")).toBe(true);
  });

  it("adds no paused note when the server doesn't say (older servers)", () => {
    const old = structuredClone(FULL);
    delete old.window.paused;
    expect(draw(old)).not.toContain("dagwick-rv-paused");
  });

  it("hides a section without data and closes up the rest", () => {
    const noPathData = { critical_path: { reason: "no_successful_runs" as const, run_id: null, tasks: [] } };
    const noPath = draw(variant(noPathData));
    expect(noPath).not.toContain('aria-label="Critical path"');
    expect(count(noPath, /class="dagwick-rv-card/g)).toBe(2);
    expect(noPath).not.toContain("dagwick-drift-pick"); // nothing to highlight in

    const neither = draw(variant({ ...noPathData, drift: { reason: "no_runs", periods: null, rows: [] } }));
    expect(neither).not.toContain("dagwick-rv-cols");
    expect(count(neither, /class="dagwick-rv-card/g)).toBe(1);
    expect(before(neither, "dagwick-rl-strip", 'aria-label="Retry outcomes"')).toBe(true);

    const noRetries = draw(variant({ retries: { tasks: [], reason: "no_runs" } }));
    expect(noRetries).not.toContain('aria-label="Retry outcomes"');
    expect(count(noRetries, /class="dagwick-rv-card/g)).toBe(2);
  });

  it("keeps the retry outcomes card when no task retried: that is worth saying", () => {
    const html = draw(variant({ retries: { tasks: [], flaky_runs: null } }));
    expect(html).toContain("No task needed a retry in 30 days");
  });
});

describe("the section checks", () => {
  it("draws the critical path only with a run that has a duration", () => {
    expect(hasCriticalPath(FULL.critical_path)).toBe(true);
    expect(hasCriticalPath({ ...FULL.critical_path, reason: "no_successful_runs" })).toBe(false);
    expect(hasCriticalPath({ ...FULL.critical_path, run_id: null })).toBe(false);
    expect(hasCriticalPath({ ...FULL.critical_path, duration_seconds: 0 })).toBe(false);
  });

  it("draws retry outcomes unless the section says why not", () => {
    expect(hasRetryOutcomes(FULL.retries)).toBe(true);
    expect(hasRetryOutcomes({ ...FULL.retries, tasks: [] })).toBe(true);
    expect(hasRetryOutcomes({ ...FULL.retries, reason: "no_runs" })).toBe(false);
  });
});

describe("ReliabilityView, ready to be its own tab", () => {
  it("needs only the DAG id, and shows the skeleton until the response arrives", () => {
    const html = renderToStaticMarkup(<ReliabilityView dagId="etl daily" />);
    expect(html).toContain('aria-busy="true"');
  });
});
