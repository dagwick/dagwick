import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { summarise } from "./fleetReliability";
import { fleetCsv } from "./csv";
import { Fleet, LevelMark, ReliabilitySummary, RowReliability, fleetRows, sortOptions, withReliability } from "./FleetView";
import type { FleetDag, FleetReliability, ReliabilityLevelName } from "./types";

// No browser in these tests: the page reads only the URL's query and builds links against the base URI.
(globalThis as { window?: unknown }).window ??= { location: { search: "" } };
(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const LABEL: Record<ReliabilityLevelName, string> = {
  reliable: "Reliable",
  at_risk: "At risk",
  unreliable: "Unreliable",
  not_enough_runs: "Not enough runs",
};

function reliability(level: ReliabilityLevelName, seconds: number | null, estimated = false): FleetReliability {
  return {
    level,
    label: LABEL[level],
    reasons: [{ code: "x", text: "Last run failed" }],
    runs: 40,
    time_lost:
      seconds === null
        ? {
            seconds: null,
            estimated: false,
            runs: 0,
            window_runs: 0,
            share_pct: null,
            breakdown: null,
            reason: "no_runs",
          }
        : {
            seconds,
            estimated,
            runs: estimated ? 10 : 40,
            window_runs: 40,
            share_pct: 4,
            breakdown: { retries: seconds, queue: 0, scheduling: 0 },
            reason: null,
          },
  };
}

function dag(dag_id: string, score: number, rel?: FleetReliability): FleetDag {
  return {
    dag_id,
    score,
    grade: score >= 90 ? "A" : score >= 80 ? "B" : "C",
    counts: { pass: 1, warn: 0, fail: 0, skip: 0, ack: 0 },
    is_paused: false,
    owners: "data",
    issues: [],
    ...(rel && { reliability: rel }),
  };
}

const FLEET = [
  dag("ingest_orders", 95, reliability("unreliable", 3600)),
  dag("load_ledger", 70, reliability("at_risk", 754, true)),
  dag("daily_report", 85, reliability("reliable", 0)),
  dag("new_dag", 60, reliability("not_enough_runs", null)),
  dag("unread", 75),
];

const draw = (dags: FleetDag[]) => renderToStaticMarkup(<Fleet dags={dags} truncated={false} />);
/** The text between the tags, for comparing what a reader sees. Static markup from React: not a sanitiser. */
const text = (html: string) =>
  html
    .split(/<[^>]*>/)
    .join("")
    .split("&#x27;")
    .join("'");

describe("the fleet page with reliability", () => {
  const html = draw(FLEET);

  it("sums the fleet up in one line", () => {
    expect(text(html)).toContain(
      "Run reliability 1 DAG unreliable · 1 at risk · ~1h 12m lost to retries and queues in 30 days",
    );
  });

  it("links the DAGs that lost the most time, most first", () => {
    const top = html.slice(html.indexOf("Most time lost:"), html.indexOf("dagwick-frv-chips"));
    expect([...top.matchAll(/class="dagwick-frv-dag"[^>]*>([^<]+)</g)].map((m) => m[1])).toEqual([
      "ingest_orders",
      "load_ledger",
    ]);
    expect(top).toContain('href="http://airflow.test/dags/ingest_orders/plugin/dagwick"');
  });

  it("offers a filter chip per level with its count", () => {
    const start = html.indexOf('aria-label="Filter by reliability">');
    const chips = html.slice(start, html.indexOf("</section>", start)).replace(/^[^>]*>/, "");
    expect(text(chips).replace(/\s+/g, " ")).toBe("Unreliable 1At risk 1Reliable 1");
    expect(chips.match(/aria-pressed="false"/g)).toHaveLength(3);
  });

  it("adds the Reliability and Time lost columns, with a header", () => {
    expect(html).toContain('<div class="dagwick-rows-head" aria-hidden="true">');
    expect(text(html)).toContain("Reliability");
    expect(text(html)).toContain("Time lost (30 d)");
    expect(html).toContain("dagwick-list dagwick-list--rv");
    expect(html.match(/class="dagwick-row-rv"/g)).toHaveLength(FLEET.length);
  });

  it("offers the reliability sorts in the Sort menu", () => {
    expect(sortOptions(true).map((o) => o.label)).toEqual([
      "Needs care",
      "Healthiest",
      "A–Z",
      "Least reliable",
      "Most time lost",
    ]);
  });

  it("sorts with one menu, not a row of buttons", () => {
    expect(html).not.toContain("dagwick-seg");
    expect(text(html)).toContain("Sort: Needs care");
  });

  it("still sorts by score first", () => {
    const order = [...html.matchAll(/class="dagwick-row-name">([^<]+)</g)].map((m) => m[1]);
    expect(order).toEqual(["new_dag", "load_ledger", "unread", "daily_report", "ingest_orders"]);
  });

  it("says reliability doesn't change the grade", () => {
    expect(text(html)).toContain("Success rates, reliability and time lost aren't graded.");
  });
});

describe("the fleet page from an older server", () => {
  const html = draw([dag("a", 80), dag("b", 90)]);

  it("looks as it did before", () => {
    expect(html).not.toContain("dagwick-frv");
    expect(html).not.toContain("dagwick-rows-head");
    expect(html).not.toContain("dagwick-row-rv");
    expect(html).not.toContain("dagwick-list--rv");
    expect(html).not.toContain("Least reliable");
    expect(html).not.toContain("Most time lost");
  });

  it("leaves the reliability sorts out of the Sort menu", () => {
    expect(sortOptions(false).map((o) => o.name)).toEqual(["worst", "best", "name"]);
  });
});

describe("a row's reliability cells", () => {
  const cells = (d: FleetDag) => renderToStaticMarkup(<RowReliability dag={d} />);

  it("shows the level as a mark and a word, with the reasons as its tooltip", () => {
    const html = cells(FLEET[0]);
    expect(html).toContain('title="Unreliable:\nLast run failed"');
    expect(html).toContain("dagwick-lmark--unreliable");
    expect(text(html)).toContain("Unreliable");
  });

  it("shows time lost, an estimate marked, with words for screen readers", () => {
    const html = cells(FLEET[1]);
    expect(text(html)).toContain("Time lost in 30 days: ~12m 34s lost");
    expect(html).toContain("Estimated from the newest 10 of 40 runs");
    expect(html).toContain('<span class="dagwick-row-lost-unit dagwick-muted" aria-hidden="true"> lost</span>');
  });

  it("shows a dash, without the unit, when there is no figure", () => {
    for (const d of [FLEET[3], FLEET[4]]) {
      const html = cells(d);
      expect(html).toContain("days: </span>–</span>");
      expect(html).not.toContain("dagwick-row-lost-unit");
    }
  });

  it("says when reliability couldn't be read", () => {
    const html = cells(FLEET[4]);
    expect(html).toContain('title="Reliability couldn&#x27;t be read for this DAG"');
    expect(html).not.toContain("dagwick-lmark");
  });
});

describe("level marks", () => {
  it("use shape as well as colour", () => {
    const mark = (level: ReliabilityLevelName) => renderToStaticMarkup(<LevelMark level={level} />);
    expect(mark("unreliable")).toContain("<rect");
    expect(mark("at_risk")).toContain('<circle cx="5" cy="5" r="4"');
    expect(mark("reliable")).toContain('<circle cx="5" cy="5" r="4"');
    expect(mark("not_enough_runs")).toContain('fill="none"');
    for (const level of Object.keys(LABEL) as ReliabilityLevelName[]) {
      expect(mark(level)).toContain(`dagwick-lmark--${level}`);
      expect(mark(level)).toContain('aria-hidden="true"');
    }
  });
});

describe("the summary's filter chips", () => {
  const chips = (level?: "unreliable" | "at_risk" | "reliable") =>
    renderToStaticMarkup(
      <ReliabilitySummary summary={summarise(FLEET.slice(0, 1))} level={level} onLevel={() => {}} />,
    );

  it("disable a level no DAG has", () => {
    expect(chips().match(/disabled=""/g)).toHaveLength(2);
  });

  it("mark the chosen level, which stays clickable to clear it", () => {
    const html = chips("unreliable");
    expect(html).toContain('class="dagwick-frv-chip is-active" aria-pressed="true"');
  });

  it("names no DAG when none lost time", () => {
    const html = renderToStaticMarkup(<ReliabilitySummary summary={summarise([FLEET[2]])} onLevel={() => {}} />);
    expect(html).not.toContain("Most time lost");
    expect(text(html)).toContain("nothing lost to retries and queues");
  });
});

describe("the ack filters (#206)", () => {
  const counts = (ack: number) => ({ pass: 1, warn: 0, fail: 0, skip: 0, ack });
  const ACKS: FleetDag[] = [
    { ...dag("acked", 90), counts: counts(2) },
    { ...dag("expired", 70), counts: counts(0), expired_acks: 1 },
    { ...dag("both", 80), counts: counts(1), expired_acks: 2 },
    dag("plain", 95),
  ];
  const names = (html: string) => [...html.matchAll(/class="dagwick-row-name">([^<]+)</g)].map((m) => m[1]);

  it("turn the acknowledged and acks expired stats into toggles", () => {
    const html = draw(ACKS);
    expect(html).toMatch(/<button type="button" class="dagwick-stat dagwick-stat--filter" aria-pressed="false" title="Show only the DAGs that acknowledge a check"><span class="dagwick-stat-value">3<\/span><span class="dagwick-stat-label">acknowledged</);
    expect(html).toMatch(/class="dagwick-stat dagwick-stat--fail dagwick-stat--filter" aria-pressed="false"[^>]*><span class="dagwick-stat-value">3<\/span><span class="dagwick-stat-label">acks expired</);
    expect(names(html)).toHaveLength(4);
    expect(html).not.toContain("dagwick-fchip");
  });

  it("narrow the list to the DAGs with an ack, shown as a chip", () => {
    const html = renderToStaticMarkup(<Fleet dags={ACKS} truncated={false} ack="acknowledged" />);
    expect(names(html)).toEqual(["both", "acked"]);
    expect(html).toMatch(/dagwick-stat--filter is-active" aria-pressed="true"[^>]*><span class="dagwick-stat-value">3<\/span><span class="dagwick-stat-label">acknowledged/);
    expect(text(html)).toContain("2 of 4 DAGs");
    expect(text(html)).toContain("Acknowledged ✕");
  });

  it("narrow the list to the DAGs with an expired ack", () => {
    const html = renderToStaticMarkup(<Fleet dags={ACKS} truncated={false} ack="expired" />);
    expect(names(html)).toEqual(["expired", "both"]);
    expect(text(html)).toContain("Ack expired ✕");
  });

  it("are plain figures, not buttons, for the other stats", () => {
    const html = draw(ACKS);
    expect(html).toContain('<div class="dagwick-stat"><span class="dagwick-stat-value">4</span><span class="dagwick-stat-label">DAGs</span></div>');
  });

  it("apply with the other filters, and to the CSV", () => {
    expect(fleetRows(ACKS, { ack: "acknowledged" }).map((d) => d.dag_id)).toEqual(["both", "acked"]);
    expect(fleetRows(ACKS, { ack: "expired", grade: "B" }).map((d) => d.dag_id)).toEqual(["both"]);
    expect(fleetRows(ACKS, { ack: "acknowledged", query: "ACK" }).map((d) => d.dag_id)).toEqual(["acked"]);
    expect(fleetRows(ACKS, {}).map((d) => d.dag_id)).toEqual(["expired", "both", "acked", "plain"]);
    const csv = fleetCsv(fleetRows(ACKS, { ack: "expired" })).split("\r\n");
    expect(csv.slice(1, -1).map((r) => r.split(",")[0])).toEqual(["expired", "both"]);
  });
});

describe("while reliability is loading", () => {
  const scores = FLEET.map(({ reliability: _, ...d }) => d);
  const html = renderToStaticMarkup(<Fleet dags={scores} truncated={false} pending />);

  it("shows every DAG's score and keeps the room for reliability", () => {
    for (const d of scores) expect(html).toContain(d.dag_id);
    expect(html).toContain("dagwick-list--rv");
    expect(html).toContain('aria-busy="true"');
    expect(text(html)).toContain("Reading the last 30 days of runs…");
    expect(html).not.toContain("couldn't be read");
  });

  it("holds the CSV back, so it never misses its reliability columns", () => {
    expect(html).toMatch(/<button[^>]*dagwick-csv[^>]*disabled=""/);
    expect(draw(FLEET)).not.toMatch(/<button[^>]*dagwick-csv[^>]*disabled=""/);
  });

  it("looks as it did before reliability existed when the read failed", () => {
    expect(draw(scores)).not.toContain("dagwick-list--rv");
  });
});

describe("withReliability", () => {
  it("adds each DAG's reliability by id, and leaves the list alone until it has loaded", () => {
    const dags = [dag("a", 90), dag("b", 80)];
    expect(withReliability(dags)).toBe(dags);
    const found = { a: reliability("at_risk", 5), gone: reliability("reliable", 0) };
    expect(withReliability(dags, found).map((d) => d.reliability?.level)).toEqual(["at_risk", undefined]);
  });
});
