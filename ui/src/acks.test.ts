import { describe, expect, it } from "vitest";

import { ACK_FILTER_LABEL, ackCount, ackLabel, inCheckFilter, isAckCheck, matchesAck } from "./acks";
import type { CheckResult, Status } from "./types";

const counts = (ack: number) => ({ pass: 1, warn: 0, fail: 0, skip: 0, ack });

function check(id: string, status: Status, over: Partial<CheckResult> = {}): CheckResult {
  return {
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
  };
}

describe("the fleet's ack filters", () => {
  it("keep the DAGs with an ack, or with an expired one", () => {
    expect(matchesAck({ counts: counts(2) }, "acknowledged")).toBe(true);
    expect(matchesAck({ counts: counts(0), expired_acks: 1 }, "acknowledged")).toBe(false);
    expect(matchesAck({ counts: counts(0), expired_acks: 1 }, "expired")).toBe(true);
    expect(matchesAck({ counts: counts(2) }, "expired")).toBe(false); // older servers omit expired_acks
  });

  it("keep every DAG when off", () => {
    expect(matchesAck({ counts: counts(0) })).toBe(true);
  });

  it("have chip labels", () => {
    expect(ACK_FILTER_LABEL).toEqual({ acknowledged: "Acknowledged", expired: "Ack expired" });
  });
});

describe("the DAG tab's Acknowledged list", () => {
  const acked = check("catchup", "ack", { ack_reason: "backfills", ack_until: "2027-03-01" });
  const expired = check("retries", "fail", { ack_reason: "not idempotent", ack_expired: "2026-01-01" });
  const failing = check("owner", "fail");
  const passing = check("docs", "pass");
  const all = [acked, expired, failing, passing];
  const ids = (filter: Parameters<typeof inCheckFilter>[1]) =>
    all.filter((c) => inCheckFilter(c, filter)).map((c) => c.id);

  it("holds the acks and the expired acks", () => {
    expect(all.filter(isAckCheck)).toEqual([acked, expired]);
    expect(ids("acks")).toEqual(["catchup", "retries"]);
  });

  it("leaves the other tabs as they were", () => {
    expect(ids("attention")).toEqual(["retries", "owner"]);
    expect(ids("passed")).toEqual(["docs"]);
    expect(ids("all")).toEqual(["catchup", "retries", "owner", "docs"]);
  });

  it("counts both kinds", () => {
    expect(ackCount({ counts: counts(2), expired_acks: 1 })).toBe(3);
    expect(ackCount({ counts: counts(0) })).toBe(0);
  });

  it("labels each ack with its end date, or when it expired", () => {
    expect(ackLabel(acked)).toBe("Acknowledged until 2027-03-01");
    expect(ackLabel(check("x", "ack", { ack_reason: "r" }))).toBe("Acknowledged");
    expect(ackLabel(expired)).toBe("Ack expired on 2026-01-01");
  });
});
