import { describe, expect, it } from "vitest";

import {
  LEVEL_ORDER,
  TOP_LOSERS,
  byReliability,
  byTimeLost,
  levelTip,
  lostText,
  lostTip,
  summarise,
  summaryLine,
} from "./fleetReliability";
import type { FleetDag, FleetReliability, FleetTimeLost, ReliabilityLevelName } from "./types";

const lost = (seconds: number | null, over: Partial<FleetTimeLost> = {}): FleetTimeLost => ({
  seconds,
  estimated: false,
  runs: 8,
  window_runs: 8,
  share_pct: seconds === null ? null : 2.5,
  breakdown: seconds === null ? null : { retries: seconds, queue: 0, scheduling: 0 },
  reason: seconds === null ? "no_runs" : null,
  ...over,
});

const LABEL: Record<ReliabilityLevelName, string> = {
  reliable: "Reliable",
  at_risk: "At risk",
  unreliable: "Unreliable",
  not_enough_runs: "Not enough runs",
};

function dag(
  dag_id: string,
  level?: ReliabilityLevelName,
  seconds: number | null = 0,
  over: Partial<FleetDag> = {},
): FleetDag {
  const reliability: FleetReliability | undefined = level && {
    level,
    label: LABEL[level],
    reasons: [{ code: "x", text: `${dag_id} reason` }],
    runs: 8,
    time_lost: lost(seconds),
  };
  return {
    dag_id,
    score: 80,
    grade: "B",
    counts: { pass: 1, warn: 0, fail: 0, skip: 0, ack: 0 },
    is_paused: false,
    owners: "data",
    issues: [],
    reliability,
    ...over,
  };
}

const ids = (dags: FleetDag[]) => dags.map((d) => d.dag_id);

describe("sorting", () => {
  it("puts the least reliable first, then more time lost, then the lower score", () => {
    const dags = [
      dag("ok", "reliable", 10),
      dag("none"),
      dag("new", "not_enough_runs", null),
      dag("risk_small", "at_risk", 60),
      dag("bad", "unreliable", 5),
      dag("risk_big", "at_risk", 600),
      dag("risk_small_low", "at_risk", 60, { score: 40 }),
    ];
    expect(ids([...dags].sort(byReliability))).toEqual([
      "bad",
      "risk_big",
      "risk_small_low",
      "risk_small",
      "ok",
      "new",
      "none",
    ]);
  });

  it("orders the levels worst first", () => {
    expect(Object.entries(LEVEL_ORDER).sort((a, b) => a[1] - b[1])).toEqual([
      ["unreliable", 0],
      ["at_risk", 1],
      ["reliable", 2],
      ["not_enough_runs", 3],
    ]);
  });

  it("puts the most time lost first, unknown last, ties by name", () => {
    const dags = [dag("b", "reliable", 30), dag("none"), dag("a", "reliable", 30), dag("big", "at_risk", 900)];
    dags.push(dag("no_runs", "not_enough_runs", null));
    expect(ids(dags.sort(byTimeLost))).toEqual(["big", "a", "b", "no_runs", "none"]);
  });
});

describe("summarise", () => {
  it("counts the levels, sums time lost and names the top losers", () => {
    const dags = [
      dag("a", "unreliable", 3600),
      dag("b", "unreliable", 120),
      dag("c", "at_risk", 2400),
      dag("d", "reliable", 0),
      dag("e", "reliable", 600),
      dag("f", "not_enough_runs", null),
      dag("old_server"),
    ];
    const s = summarise(dags);
    expect(s.known).toBe(6);
    expect(s.counts).toEqual({ unreliable: 2, at_risk: 1, reliable: 2, not_enough_runs: 1 });
    expect(s.lostSeconds).toBe(6720);
    expect(s.estimated).toBe(false);
    expect(s.top).toEqual([
      { dagId: "a", seconds: 3600 },
      { dagId: "c", seconds: 2400 },
      { dagId: "e", seconds: 600 },
    ]);
    expect(s.top).toHaveLength(TOP_LOSERS);
  });

  it("says when part of the total is estimated", () => {
    const d = dag("a", "at_risk", 100);
    d.reliability!.time_lost = lost(100, { estimated: true, runs: 10, window_runs: 40 });
    expect(summarise([d, dag("b", "reliable", 50)]).estimated).toBe(true);
  });

  it("names no DAG when none lost any time", () => {
    expect(summarise([dag("a", "reliable", 0), dag("b")]).top).toEqual([]);
  });

  it("knows nothing on an older server", () => {
    expect(summarise([dag("a"), dag("b")]).known).toBe(0);
  });
});

describe("summaryLine", () => {
  it("reads like the issue's example", () => {
    const s = summarise([
      ...["a", "b", "c"].map((id) => dag(id, "unreliable", 0)),
      ...Array.from({ length: 7 }, (_, i) => dag(`r${i}`, "at_risk", 0)),
      dag("x", "reliable", 6120),
    ]);
    expect(summaryLine(s)).toBe("3 DAGs unreliable · 7 at risk · 1h 42m lost to retries and queues in 30 days");
  });

  it("uses the singular, marks estimates and says when nothing was lost", () => {
    const est = dag("a", "unreliable", 90);
    est.reliability!.time_lost = lost(90, { estimated: true });
    expect(summaryLine(summarise([est]), 7)).toBe(
      "1 DAG unreliable · 0 at risk · ~1m 30s lost to retries and queues in 7 days",
    );
    expect(summaryLine(summarise([dag("a", "reliable", 0)]))).toBe(
      "0 DAGs unreliable · 0 at risk · nothing lost to retries and queues in 30 days",
    );
  });
});

describe("cells", () => {
  it("writes time lost, marks an estimate and leaves unknowns as a dash", () => {
    expect(lostText(dag("a", "at_risk", 754))).toBe("12m 34s");
    const est = dag("a", "at_risk", 3900);
    est.reliability!.time_lost = lost(3900, { estimated: true });
    expect(lostText(est)).toBe("~1h 05m");
    const none = dag("a", "reliable", 0);
    none.reliability!.time_lost = lost(0, { estimated: true });
    expect(lostText(none)).toBe("0s");
    expect(lostText(dag("a", "not_enough_runs", null))).toBe("–");
    expect(lostText(dag("a"))).toBe("–");
    const unreadable = dag("a", "reliable", 0);
    unreadable.reliability!.time_lost = null;
    expect(lostText(unreadable)).toBe("–");
  });

  it("splits retries and queue in the tooltip and says where the number comes from", () => {
    const d = dag("a", "at_risk", 400);
    d.reliability!.time_lost = lost(400, {
      breakdown: { retries: 300, queue: 70, scheduling: 30 },
      estimated: true,
      runs: 10,
      window_runs: 42,
    });
    expect(lostTip(d).split("\n")).toEqual([
      "Retries 5m 00s",
      "Queue 1m 10s",
      "Scheduling 30s",
      "Only time on the critical path, which delayed runs",
      "Estimated from the newest 10 of 42 runs",
    ]);
  });

  it("says when queue times weren't recorded", () => {
    const d = dag("a", "at_risk", 300);
    d.reliability!.time_lost = lost(300, {
      breakdown: { retries: 300, queue: null, scheduling: null },
      reason: "no_queue_times",
    });
    expect(lostTip(d).split("\n")).toEqual([
      "Retries 5m 00s",
      "Queue times weren't recorded: retries only",
      "Only time on the critical path, which delayed runs",
    ]);
  });

  it("explains a missing figure", () => {
    expect(lostTip(dag("a", "not_enough_runs", null))).toBe("No finished runs in 30 days");
    const unreadable = dag("a", "reliable", 0);
    unreadable.reliability!.time_lost = null;
    expect(lostTip(unreadable)).toMatch(/couldn't be read/);
  });

  it("gives the level's reasons", () => {
    expect(levelTip(dag("a", "unreliable", 0))).toBe("Unreliable:\na reason");
    expect(levelTip(dag("a"))).toBe("");
  });
});
