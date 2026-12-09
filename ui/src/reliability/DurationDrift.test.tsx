import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { DurationDrift as Section } from "../types";
import { CriticalPath } from "./CriticalPath";
import {
  DurationDrift,
  driftSummary,
  periodsText,
  rowFacts,
  rowLabel,
  shortDate,
  signedDuration,
  signedPct,
} from "./DurationDrift";
// Written by the backend: tests/test_duration_drift.py checks it is what it returns.
import fixtures from "./fixtures/drift.json";
import path5 from "./fixtures/critical-path-5.json";

(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const S = fixtures as unknown as Record<string, Section>;
const draw = (data: Section, selected: string | null = null, onSelect?: (t: string | null) => void) =>
  renderToStaticMarkup(<DurationDrift data={data} selected={selected} onSelect={onSelect} />);
/** The text between the tags, for comparing what a reader sees. Static markup from React: not a sanitiser. */
const text = (html: string) => html.split(/<[^>]*>/).join("");

describe("formatting", () => {
  it("signs durations and percentages with a real minus", () => {
    expect(signedDuration(58)).toBe("+58s");
    expect(signedDuration(-8)).toBe("−8s");
    expect(signedDuration(62)).toBe("+1m 02s");
    expect(signedPct(19.4)).toBe("+19 %");
    expect(signedPct(-4)).toBe("−4 %");
  });

  it("writes a change point's day as 26 Nov", () => {
    expect(shortDate("2026-11-26")).toBe("26 Nov");
    expect(shortDate("2027-01-03")).toBe("3 Jan");
  });

  it("names the periods: weeks of the window, or halves of a busy DAG's runs", () => {
    expect(periodsText(S.regressed, 30)).toBe("prior 3 weeks → last 7 days");
    expect(periodsText(S.busy, 30)).toBe("older 4 runs → newer 3 runs");
  });

  it("labels each kind of row", () => {
    const [task, wait] = S.regressed.rows;
    expect(rowLabel(task)).toBe("`transform`");
    expect(rowLabel(wait)).toBe("waiting in the queue");
    expect(rowLabel(S.speedup.rows[1])).toBe("retries on `transform`");
    expect(rowLabel(S.spread.rows[3])).toBe("2 others");
    expect(rowLabel({ kind: "unattributed", task_id: null, seconds: 1 })).toBe("unattributed");
    expect(rowLabel({ kind: "gaps", task_id: null, seconds: 1 })).toBe("time between tasks");
  });

  it("gives each row its medians and run counts for the tooltip", () => {
    const p = S.regressed.periods!;
    expect(rowFacts(S.regressed.rows[0], p.prior, p.recent)).toEqual([
      "+55s on the typical run",
      "before: 20s (median of 6 runs)",
      "now: 1m 15s (median of 4 runs)",
    ]);
  });
});

describe("the drift chart", () => {
  const html = draw(S.regressed);

  it("heads with the typical run before and now, the change and when it started", () => {
    expect(text(html)).toContain("37s → 1m 44s");
    expect(html).toContain('dagwick-drift-pct dagwick-num dagwick-drift-pct--slower">+181 %<');
    expect(text(html)).toContain("slower since 27 Nov");
  });

  it("has one takeaway line, with task names as code", () => {
    expect(html).toContain('<p class="dagwick-cp-takeaway"><code>transform</code> accounts for 82 % of the slowdown.</p>');
  });

  it("draws slower rows to the right of zero, waiting hatched, with signed values", () => {
    expect(html.match(/class="dagwick-drift-row"/g)).toHaveLength(2);
    expect(html).toMatch(/<rect x="50" [^>]*class="dagwick-drift-bar dagwick-drift-bar--slower"/);
    expect(html).toMatch(/class="dagwick-drift-bar dagwick-drift-bar--waiting" fill="url\(#dagwick-drift-hatch-/);
    expect(html).toContain(">+55s<");
    expect(html).toContain(">+12s<");
  });

  it("scales bars to the largest change", () => {
    expect(html).toMatch(/<rect x="50" y="1.5" width="50"/);
    expect(html).toMatch(/<rect x="50" y="1.5" width="10.909/);
  });

  it("draws a speed-up to the left of zero, in green", () => {
    const fast = draw(S.speedup);
    expect(fast).toMatch(/<rect x="0" y="1.5" width="50" [^>]*dagwick-drift-bar--faster/);
    expect(fast).toMatch(/<rect x="33.33\d*" y="1.5" width="16.66\d*" [^>]*dagwick-drift-bar--faster/);
    expect(fast).toContain('dagwick-drift-value dagwick-num dagwick-drift-value--faster">−1m 00s<');
    expect(fast).toContain("dagwick-drift-pct--faster");
    expect(text(fast)).toContain("faster since 27 Nov");
  });

  it("sums the rest into one grey row", () => {
    const spread = draw(S.spread);
    expect(spread.match(/class="dagwick-drift-row"/g)).toHaveLength(4);
    expect(spread).toContain("dagwick-drift-bar--rest");
    expect(text(spread)).toContain("No single task: the slowdown is spread across 5 tasks.");
  });

  it("says which periods it compares", () => {
    expect(html).toContain('<p class="dagwick-drift-foot">typical run · prior 3 weeks → last 7 days</p>');
    expect(draw(S.busy)).toContain("typical run · older 4 runs → newer 3 runs");
  });

  it("is summarised for screen readers, with a table", () => {
    expect(driftSummary(S.regressed)).toBe("Typical run from 37s to 1m 44s, +1m 07s");
    expect(html).toContain('role="group" aria-label="Typical run from 37s to 1m 44s, +1m 07s"');
    expect(html).toContain("<caption>What changed the typical run, in seconds (positive made it slower)</caption>");
  });

  it("makes task rows buttons only when it can highlight them", () => {
    expect(html).not.toContain("dagwick-drift-pick");
    const picking = draw(S.regressed, "transform", () => {});
    expect(picking).toContain('class="dagwick-drift-row dagwick-drift-row--selected"');
    expect(picking).toContain('aria-pressed="true"');
    expect(picking.match(/dagwick-drift-pick/g)).toHaveLength(1); // waiting is no task
  });
});

describe("the other states", () => {
  it("says Stable in one green line", () => {
    expect(draw(S.stable)).toContain(
      '<p class="dagwick-drift-stable">Stable · typical run 2m 00s, ±3 % vs the prior 3 weeks</p>',
    );
    expect(draw(S.stable)).not.toContain("dagwick-drift-chart");
  });

  it("says when there aren't enough runs to compare", () => {
    expect(text(draw(S.not_enough_runs))).toContain("Not enough runs to compare yet");
  });

  it("draws nothing without runs", () => {
    expect(draw({ ...S.not_enough_runs, reason: "no_runs" })).toBe("");
  });
});

describe("the highlight in the critical path", () => {
  it("outlines the picked task", () => {
    const data = path5 as Parameters<typeof CriticalPath>[0]["data"];
    const picked = data.tasks[1].task_id;
    const html = renderToStaticMarkup(<CriticalPath data={data} dagId="d" highlight={picked} />);
    expect(html.match(/dagwick-cp-row--highlight/g)).toHaveLength(1);
    expect(renderToStaticMarkup(<CriticalPath data={data} dagId="d" />)).not.toContain("--highlight");
  });
});
