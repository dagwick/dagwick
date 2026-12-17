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
  /** Why the DAG breaks this check on purpose (status "ack"), also kept once the ack expired. */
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
  /** The line of the DAG file to look at; set when the check needs work and the line is known. */
  line?: number | null;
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

/** Time lost on the fleet page (#176): the DAG tab's measure from each DAG's newest runs. */
export interface FleetTimeLost {
  /** Seconds lost to retries and waiting on the critical path, scaled to the window; null without runs. */
  seconds: number | null;
  /** True when the DAG ran more than the runs read, so the total is scaled up. */
  estimated: boolean;
  /** Runs read, and finished runs in the window. */
  runs: number;
  window_runs: number;
  share_pct: number | null;
  breakdown: TimeLostParts | null;
  reason: "no_runs" | "no_critical_path" | "no_queue_times" | null;
}

/** A DAG's run reliability on the fleet page (#176). Never part of the score. */
export interface FleetReliability {
  level: ReliabilityLevelName;
  label: string;
  reasons: { code: string; text: string }[];
  /** Finished runs in the window. */
  runs: number;
  /** null when the DAG's task graph couldn't be read. */
  time_lost: FleetTimeLost | null;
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
  /** Missing on older servers, or when it couldn't be read. */
  reliability?: FleetReliability;
}

export interface FleetReport {
  dags: FleetDag[];
  truncated: boolean;
}

export interface PluginProps {
  dagId?: string;
}

/** A finished run named in the Run reliability summary. */
export interface ReliabilityRunRef {
  run_id: string;
  state: string | null;
  end: string | null;
}

/** Is the data fresh (#149)? A DAG without a schedule is never stale. */
export interface ReliabilityFreshness {
  scheduled: boolean;
  /** manual, once, continuous, assets or unsupported; null when scheduled. */
  no_schedule_reason: string | null;
  expected_interval_seconds: number | null;
  stale: boolean;
}

/** The "summary" section of the Run reliability response (#167, #169). */
export interface ReliabilitySummary {
  runs: number;
  succeeded: number;
  failed: number;
  success_rate: number | null;
  tasks_finished: number;
  tasks_retried: number;
  retry_rate: number | null;
  last_run: ReliabilityRunRef | null;
  last_failure: ReliabilityRunRef | null;
  last_success: ReliabilityRunRef | null;
  quiet_days: number;
  failed_recently: number;
  /** null when the schedule could not be read. */
  freshness: ReliabilityFreshness | null;
  reason: "no_runs" | null;
}

export type ReliabilityLevelName = "not_enough_runs" | "unreliable" | "at_risk" | "reliable";

/** The "level" section (#169): can I rely on this DAG? Never part of the score. */
export interface ReliabilityLevel {
  level: ReliabilityLevelName;
  label: string;
  /** Why: every rule that matched (for Reliable, the rules it passed). */
  reasons: { code: string; text: string }[];
  thresholds: {
    reliable_success: number;
    unreliable_success: number;
    reliable_retry_rate: number;
    quiet_days: number;
    min_runs: number;
  };
  reason: "not_enough_runs" | null;
}

/** The "window" section: what the response is based on (#167). */
export interface ReliabilityWindow {
  days: number;
  /** Every finished run in the window: the summary and the level count them all. */
  runs: number;
  /** The newest runs the charts read, at most 500 (older servers omit it). */
  chart_runs?: number;
  detail_runs: number;
  /** The charts read fewer runs than the window has. */
  truncated: boolean;
  generated_at: string;
  /** The DAG version of the latest task graph (older servers omit it). */
  graph_version?: string | null;
  /** Detail runs read with the latest graph, an older version's graph, or the latest because their version is unknown. */
  graph_versions?: { latest: number; older: number; unknown: number };
  /** Whether the DAG is paused now; null when unknown (older servers omit it). */
  paused?: boolean | null;
}

/** Retries, queue and scheduling, in seconds; queue and scheduling are null without queue times. */
export interface TimeLostParts {
  retries: number;
  queue: number | null;
  scheduling: number | null;
}

/** The parts of the "time_lost" section (#168) the summary strip reads. */
export interface TimeLost {
  seconds: number | null;
  estimated: boolean;
  share_pct: number | null;
  breakdown: TimeLostParts | null;
  top_tasks: ({ task_id: string; seconds: number } & TimeLostParts)[];
  reason: "no_runs" | "no_critical_path" | "no_queue_times" | null;
}

/** One task of the run shown on the critical path chart (#170). Times are seconds after the run's start. */
export interface CriticalPathTask {
  task_id: string;
  group: string | null;
  start: number;
  end: number;
  /** Waiting before its first start (scheduling + queue); null when unknown. */
  waiting: number | null;
  /** Tries that failed before the final one, as [start, end]. */
  failed: [number, number][];
  /** From a failed try's end to the next try's start: retry_delay, then waiting to start again. */
  between_tries: [number, number][];
  /** Time spent deferred or between a sensor's pokes, as [start, end]. */
  gaps: [number, number][];
  tries: number;
  /** Map indexes, for a mapped task. */
  mapped: number | null;
  /** The instance and try the bar links to. */
  map_index: number;
  try_number: number;
  state: string | null;
  /** On this run's critical path. */
  on_path: boolean;
  /** On this run's path, or on the path in at least half the runs. */
  critical: boolean;
  on_path_pct: number;
  /** Seconds it could have run longer without delaying the run; null on the path. */
  slack: number | null;
  setup: boolean;
  teardown: boolean;
}

export interface CriticalPathTakeaway {
  kind: "longest_on_path" | "longest_off_path" | "longest_sometimes_on_path";
  task_id: string;
  share_pct: number;
  /** One sentence, task names in backticks. */
  text: string;
}

/** The "critical_path" section of the Run reliability response (#170). */
export interface CriticalPath {
  run_id: string | null;
  start: string | null;
  duration_seconds: number | null;
  version: string | null;
  /** No run succeeded in the last 7 days, so the run comes from the whole window. */
  fallback: boolean;
  /** Successful runs "% of runs on the path" is based on. */
  runs: number;
  path: string[];
  tasks: CriticalPathTask[];
  takeaway: CriticalPathTakeaway | null;
  reason: "no_successful_runs" | null;
}

/** One retried task instance (#172), oldest first. */
export interface RetryMark {
  outcome: "recovered" | "exhausted";
  run_id: string;
  map_index: number;
}

/** A task that retried in the detail runs (#172). */
export interface RetryTask {
  task_id: string;
  pattern: "failing" | "flaky" | "occasional";
  /** Task instances that retried (mapped: per map index). */
  retried: number;
  recovered: number;
  exhausted: number;
  /** Runs it retried in, and runs it ran in. */
  retried_runs: number;
  runs: number;
  /** Map indexes that retried; null when it isn't mapped. */
  mapped: number | null;
  overhead_seconds: number;
  /** At most the newest 20; `retried` minus their count is the "+N". */
  marks: RetryMark[];
  /** The newest retried instance's final try, for its log. */
  latest: { run_id: string; map_index: number; try_number: number };
}

/** The "retries" section of the Run reliability response (#172). */
export interface RetryOutcomes {
  /** Failing first, then by retry overhead. Empty: no task needed a retry. */
  tasks: RetryTask[];
  /** Failed runs followed by a success of the same DAG version; null when versions aren't recorded. */
  flaky_runs: { recovered: number; failed: number } | null;
  reason: "no_runs" | null;
}

/** One of the two periods duration drift compares. */
export interface DriftPeriod {
  /** Successful runs in the period. */
  runs: number;
  /** Of those, the runs whose tries were read: the rows come from these. */
  detail_runs: number;
  /** Median duration of the period's successful runs. */
  typical_seconds: number;
  from: string | null;
  to: string | null;
}

/** One contributor to the change in the typical run; `seconds` is signed (positive: slower). */
export interface DriftRow {
  kind: "task" | "retries" | "waiting" | "gaps" | "others" | "unattributed";
  task_id: string | null;
  seconds: number;
  /** Medians of this part in each period (not for "others" and "unattributed"). */
  prior_seconds?: number;
  recent_seconds?: number;
  /** For "others": how many contributors were summed. */
  count?: number;
}

/** The "drift" section of the Run reliability response (#171). */
export interface DurationDrift {
  /** days: the last 7 days against the rest of the window; runs: a busy DAG's older runs against its newer ones. */
  periods: { kind: "days" | "runs"; recent_days: number; prior: DriftPeriod; recent: DriftPeriod } | null;
  change_seconds: number | null;
  change_pct: number | null;
  /** Under 10 % and under 30 s: the panel says "Stable" instead of drawing the rows. */
  stable: boolean;
  /** The largest contributors, then "others", then "unattributed": they add up to change_seconds. */
  rows: DriftRow[];
  takeaway: { kind: "whole" | "main" | "waiting" | "spread"; task_id: string | null; text: string } | null;
  /** The first day of the new level, when it explains most of the change. */
  change_point: { date: string; explains_pct: number } | null;
  reason: "no_runs" | "not_enough_runs" | null;
}

/** The whole `GET /dagwick/api/reliability` response (#167): tests/schemas/reliability.json. */
export interface Reliability {
  window: ReliabilityWindow;
  level: ReliabilityLevel;
  summary: ReliabilitySummary;
  critical_path: CriticalPath;
  drift: DurationDrift;
  retries: RetryOutcomes;
  time_lost: TimeLost;
}
