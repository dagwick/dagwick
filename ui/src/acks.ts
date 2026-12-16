/**
 * Finding acknowledged checks (#206): the fleet's ack filters and the DAG tab's
 * Acknowledged tab, so acks can be reviewed before they turn into permanent debt.
 */
import type { CheckResult, FleetDag, ScoreReport } from "./types";

/** "acknowledged": DAGs with at least one ack; "expired": DAGs with an ack that has ended. */
export type AckFilter = "acknowledged" | "expired";

export const ACK_FILTER_LABEL: Record<AckFilter, string> = {
  acknowledged: "Acknowledged",
  expired: "Ack expired",
};

/** Whether a fleet DAG passes the ack filter (no filter: every DAG). */
export function matchesAck(dag: Pick<FleetDag, "counts" | "expired_acks">, filter?: AckFilter): boolean {
  if (!filter) return true;
  return filter === "acknowledged" ? (dag.counts.ack ?? 0) > 0 : (dag.expired_acks ?? 0) > 0;
}

/** An acknowledged check, or one whose ack has expired (it counts again). */
export const isAckCheck = (c: CheckResult): boolean => c.status === "ack" || Boolean(c.ack_expired);

/** How many checks the DAG tab's Acknowledged tab lists. */
export const ackCount = (report: Pick<ScoreReport, "counts" | "expired_acks">): number =>
  (report.counts.ack ?? 0) + (report.expired_acks ?? 0);

/** The DAG tab's check lists. */
export type CheckFilter = "attention" | "all" | "passed" | "acks";

export function inCheckFilter(c: CheckResult, filter: CheckFilter): boolean {
  switch (filter) {
    case "all":
      return true;
    case "passed":
      return c.status === "pass";
    case "acks":
      return isAckCheck(c);
    default:
      return c.status === "fail" || c.status === "warn";
  }
}

/** The label above an ack's reason: its end date, or when it expired. */
export function ackLabel(c: CheckResult): string {
  if (c.ack_expired) return `Ack expired on ${c.ack_expired}`;
  return c.ack_until ? `Acknowledged until ${c.ack_until}` : "Acknowledged";
}
