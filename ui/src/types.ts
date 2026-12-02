export type Status = "pass" | "warn" | "fail" | "skip" | "ack";
export type Grade = "A" | "B" | "C" | "D" | "F";

export interface CheckResult {
  id: string;
  title: string;
  category: string;
  weight: number;
  status: Status;
  message: string;
  fix: string;
  points: number;
  items: string[];
  example: string;
  /** Why the DAG breaks this check on purpose (status "ack"). */
  ack_reason: string;
  /** Why a "# dagwick: ack" comment for this check was ignored. */
  ack_note: string;
  /** The last day the ack counts (YYYY-MM-DD), when it has an end date (older servers omit it). */
  ack_until?: string;
  /** The date an expired ack ended: the check counts again (older servers omit it). */
  ack_expired?: string;
  /** The package that registered the check: "dagwick" for built-ins, else the check pack. */
  pack?: string;
  /** Why the check matters; set when the check needs work (older servers omit it). */
  why?: string;
}

export interface ScoreReport {
  dag_id: string;
  score: number;
  grade: Grade;
  points: number;
  max_points: number;
  counts: Record<Status, number>;
  /** Checks whose "until" date has passed, so they count again (older servers omit it). */
  expired_acks?: number;
  checks: CheckResult[];
}

export interface FleetIssue {
  id: string;
  title: string;
  status: Status;
  gain: number;
}

export interface RunHealth {
  window_days: number;
  runs: number;
  succeeded: number;
  failed: number;
  success_rate: number | null;
  tasks_finished: number;
  tasks_retried: number;
  retry_rate: number | null;
  median_seconds: number | null;
  duration_trend_pct: number | null;
  last_state: string | null;
  last_end: string | null;
  truncated: boolean;
  /** Missing on older servers; null when it could not be read. */
  freshness?: Freshness | null;
}

export type NoScheduleReason = "manual" | "once" | "continuous" | "assets" | "unsupported";

/** Last success against the schedule (src/dagwick/freshness.py). */
export interface Freshness {
  scheduled: boolean;
  no_schedule_reason: NoScheduleReason | null;
  expected_interval_seconds: number | null;
  last_success: string | null;
  age_seconds: number | null;
  stale: boolean;
  stale_after_seconds: number | null;
  missed_runs: number | null;
  missed_since: string | null;
  is_paused: boolean;
}

export interface FleetHealth {
  runs: number;
  success_rate: number | null;
}

export interface HistoryPoint {
  version: number;
  created_at: string | null;
  score: number;
  grade: Grade;
  better: string[];
  worse: string[];
}

export interface ScoreHistory {
  versions: HistoryPoint[];
  truncated: boolean;
}

export interface FleetDag {
  dag_id: string;
  score: number;
  grade: Grade;
  counts: Record<Status, number>;
  /** Acks whose "until" date has passed (older servers omit it). */
  expired_acks?: number;
  is_paused: boolean;
  owners: string;
  tags?: string[];
  issues: FleetIssue[];
  health?: FleetHealth;
}

export interface FleetReport {
  dags: FleetDag[];
  truncated: boolean;
}

export interface PluginProps {
  dagId?: string;
}
