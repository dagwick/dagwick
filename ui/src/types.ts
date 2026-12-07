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
  earlier_median_seconds: number | null;
  verdict: Verdict;
  strip: StripRun[];
  /** The tasks behind the failed runs, most failures first (top 3). */
  failing_tasks?: FailingTask[];
  /** How many distinct tasks failed in the window (may exceed ``failing_tasks.length``). */
  failing_tasks_total?: number;
  /** Set while the latest runs are failing: how many in a row and since when. */
  failing_streak?: FailingStreak | null;
  /** Tasks that only succeeded after a retry, most retried runs first (top 3). */
  flaky_tasks?: FlakyTask[];
  /** How many distinct tasks needed a retry to succeed in the window. */
  flaky_tasks_total?: number;
  /** Failed runs whose next run succeeded with the same DAG version. */
  flaky_runs?: number;
  /** Missing on older servers; null when it could not be read. */
  freshness?: Freshness | null;
}

export type VerdictKind = "not_enough" | "healthy" | "flaky" | "broken" | "stale" | "failed" | "slower";

/** One line that says what the run health numbers mean; task names are in `backticks`. */
export interface Verdict {
  kind: VerdictKind;
  label: string;
  text: string;
}

/** One square of the run strip: a finished run in the window, oldest first. */
export interface StripRun {
  run_id: string;
  state: string;
  end: string | null;
  failed_task: string | null;
  /** Failed, then the next run succeeded with the same code (missing on older servers). */
  flaky?: boolean;
}

/** A task that ended ``failed`` (not ``upstream_failed``) in failed runs of the window. */
export interface FailingTask {
  task_id: string;
  /** Failed runs this task failed in (a mapped task counts once per run). */
  failed_runs: number;
  /** ``failed_runs`` as a share of all failed runs, 0–100. */
  share_pct: number;
  /** How many runs of the current failing streak this task failed in. */
  streak_runs: number;
  last_failed: string | null;
  last_run_id: string;
  /** Map index of the latest failed try, or null for an unmapped task. */
  last_map_index: number | null;
  last_try_number: number | null;
}

/** A task that ended ``success`` only on a try after the first, in the window's runs. */
export interface FlakyTask {
  task_id: string;
  /** Runs this task needed a retry in (a mapped task counts once per run). */
  retried_runs: number;
  /** ``retried_runs`` as a share of all finished runs, 0–100. */
  share_pct: number;
  last_retried: string | null;
  last_run_id: string;
  last_map_index: number | null;
  /** The try that failed before the success, for the log link. */
  failed_try_number: number | null;
}

export interface FailingStreak {
  runs: number;
  /** When the oldest run of the streak ended. */
  since: string | null;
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
  runs: number;
  detail_runs: number;
  truncated: boolean;
  generated_at: string;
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
