import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { Report } from "./DagView";
import type { CheckResult, ScoreReport, Status } from "./types";

const check = (id: string, status: Status, over: Partial<CheckResult> = {}): CheckResult => ({
  id,
  title: id,
  category: "reliability",
  weight: 10,
  status,
  message: "",
  fix: "",
  points: 0,
  items: [],
  example: "",
  ack_reason: "",
  ack_note: "",
  ...over,
});

// No browser in these tests: the report reads only the URL's query.
(globalThis as { window?: unknown }).window ??= { location: { search: "" } };
(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const REPORT: ScoreReport = {
  dag_id: "ingest",
  score: 70,
  grade: "C",
  points: 70,
  max_points: 100,
  counts: { pass: 1, warn: 0, fail: 2, skip: 0, ack: 1 },
  expired_acks: 1,
  checks: [
    check("catchup", "ack", { title: "No surprise backfills", ack_reason: "backfills one file per day", ack_until: "2027-03-01" }),
    check("retries", "fail", {
      title: "Tasks retry on failure",
      ack_reason: "inserts are not idempotent",
      ack_expired: "2026-01-01",
      ack_note: "Ack expired on 2026-01-01, so this check counts again.",
    }),
    check("owner", "fail", { title: "Has an owner" }),
    check("docs", "pass", { title: "Documented" }),
  ],
};

const draw = (report: ScoreReport, filter?: "acks" | "attention") =>
  renderToStaticMarkup(<Report report={report} filter={filter} />);
const titles = (html: string) => [...html.matchAll(/class="dagwick-check-title">([^<]+)</g)].map((m) => m[1]);
const text = (html: string) => html.split(/<[^>]*>/).join("");

describe("the DAG tab's Acknowledged tab", () => {
  it("sits after Needs attention, All checks and Passed, counting acks and expired acks", () => {
    const html = draw(REPORT);
    const tabs = [...html.matchAll(/role="tab"[^>]*>(.*?)<\/button>/g)].map((m) => text(m[1]));
    expect(tabs).toEqual(["Needs attention 2", "All checks 4", "Passed 1", "Acknowledged 2"]);
  });

  it("lists the acks with their reason and end date, and the expired acks", () => {
    const html = draw(REPORT, "acks");
    expect(html).toMatch(/aria-selected="true"[^>]*>Acknowledged/);
    expect(titles(html)).toEqual(["Tasks retry on failure", "No surprise backfills"]); // expired first: it counts
    expect(text(html)).toContain("Acknowledged until 2027-03-01backfills one file per day");
    expect(text(html)).toContain("Ack expired on 2026-01-01inserts are not idempotent");
    expect(titles(html)).not.toContain("Has an owner");
  });

  it("says so when there is no ack", () => {
    const none = { ...REPORT, counts: { ...REPORT.counts, ack: 0 }, expired_acks: 0, checks: REPORT.checks.slice(2) };
    const html = draw(none, "acks");
    expect(text(html)).toContain("Acknowledged 0");
    expect(text(html)).toContain("No check is acknowledged, and no ack has expired.");
  });

  it("leaves Needs attention as it was", () => {
    expect(titles(draw(REPORT, "attention"))).toEqual(["Tasks retry on failure", "Has an owner"]);
  });
});
