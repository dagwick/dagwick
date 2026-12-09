import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { Reliability } from "../types";
// Real runs of dev/dags/demo_reliability.py (#174), summarised by the backend:
// tests/test_reliability_golden.py checks it is what it returns.
import demo from "./fixtures/reliability-demo.json";
import { ReliabilityPanel } from "./ReliabilityView";

(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const html = renderToStaticMarkup(<ReliabilityPanel data={demo as unknown as Reliability} dagId="demo_reliability" />);

describe("the panel on the demo DAG's real runs", () => {
  it("draws the strip, the critical path, duration drift and retry outcomes", () => {
    expect(html).toContain("dagwick-rl-strip");
    expect(html).toContain('aria-label="Critical path"');
    expect(html).toContain('aria-label="Duration drift"');
    expect(html).toContain('aria-label="Retry outcomes"');
  });

  it("tags the failing and the flaky task", () => {
    expect(html).toContain("dagwick-ro-tag--failing");
    expect(html).toContain("dagwick-ro-tag--flaky");
  });

  it("says the long report is off the critical path", () => {
    expect(html).toContain("<code>build_report</code> is the longest task but off the critical path");
  });

  it("names the mapped task's five instances and the waiting", () => {
    expect(html).toContain(">×5<");
    expect(html).toMatch(/url\(#dagwick-hatch-/);
  });

  it("puts the slowdown on transform_orders", () => {
    expect(html).toContain("<code>transform_orders</code> accounts for the whole slowdown.");
    expect(html).toContain("typical run · older 18 runs → newer 17 runs");
  });
});
