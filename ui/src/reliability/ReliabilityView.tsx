import { useEffect, useState } from "react";

import { fetchReliability, useLoad } from "../api";
import type { CriticalPath as CriticalPathSection, Reliability, RetryOutcomes as RetrySection } from "../types";
import { CriticalPath } from "./CriticalPath";
import { DurationDrift, hasDrift } from "./DurationDrift";
import { RetryOutcomes } from "./RetryOutcomes";
import { SummaryStrip } from "./SummaryStrip";

/** The backend's window (WINDOW_DAYS in reliability.py), for the title while loading. */
const WINDOW_DAYS = 30;

/** Whether the critical path section has a run to draw (it hides itself otherwise). */
export const hasCriticalPath = (s: CriticalPathSection) => !s.reason && Boolean(s.run_id) && Boolean(s.duration_seconds);
/** Whether the retry outcomes section has data (an empty task list still says "no retries"). */
export const hasRetryOutcomes = (s: RetrySection) => !s.reason;

/**
 * Run reliability (#165, #173): can I rely on this DAG, and where do its runs lose
 * time? Replaces Run health on the DAG tab. Never part of the score.
 *
 * Self-contained so it can become its own Dagwick tab: it takes only `dagId`, fetches
 * `/reliability` once and owns loading and errors. Each section gets only its slice
 * of the response. On an error the panel is hidden (the rest of the DAG tab still
 * works) and the reason goes to the console.
 */
export function ReliabilityView({ dagId }: { dagId: string }) {
  const { data, error } = useLoad((s) => fetchReliability(dagId, s), [dagId]);
  useEffect(() => {
    if (error) console.error(`dagwick: could not load run reliability for DAG ${dagId}: ${error}`);
  }, [error, dagId]);
  return <ReliabilityPanel data={data} error={error} dagId={dagId} />;
}

/**
 * The panel for a response, or its loading skeleton when `data` is undefined. Nothing
 * when the response failed (`error`): the panel is hidden, as Run health was.
 *
 * - No finished runs: one line, no empty boxes.
 * - Fewer than `min_runs`: the summary strip ("Not enough runs") and one line; the
 *   sections stay hidden.
 * - Paused: a muted note above the strip.
 * - Otherwise the strip, then critical path (about 55 %) beside duration drift (about
 *   45 %), then retry outcomes across the width. A section without data is left out
 *   and the rest close up; below about 900 px the columns stack.
 */
export function ReliabilityPanel({
  data,
  error,
  dagId,
}: {
  data: Reliability | undefined;
  error?: string;
  dagId: string;
}) {
  const [picked, setPicked] = useState<string | null>(null);
  if (error) return null;
  if (!data) return <Skeleton />;
  const { window, level, summary } = data;
  const empty = window.runs === 0;
  const tooFew = !empty && level.level === "not_enough_runs";
  const path = !empty && !tooFew && hasCriticalPath(data.critical_path);
  const drift = !empty && !tooFew && hasDrift(data.drift);
  const retries = !empty && !tooFew && hasRetryOutcomes(data.retries);
  return (
    <section className="dagwick-rv" aria-label="Run reliability">
      <Head days={window.days} />
      {empty ? (
        <p className="dagwick-rv-line">No finished runs in the last {window.days} days.</p>
      ) : (
        <>
          {window.paused && (
            <p className="dagwick-rv-paused" role="note">
              Paused · numbers cover runs before it was paused
            </p>
          )}
          <SummaryStrip level={level} summary={summary} window={window} timeLost={data.time_lost} dagId={dagId} />
          {tooFew && (
            <p className="dagwick-rv-line">Run reliability appears after {level.thresholds.min_runs} finished runs.</p>
          )}
          {(path || drift) && (
            <div className="dagwick-rv-cols">
              {path && (
                <div className="dagwick-rv-card dagwick-rv-path">
                  <CriticalPath data={data.critical_path} dagId={dagId} highlight={picked} />
                </div>
              )}
              {drift && (
                <div className="dagwick-rv-card dagwick-rv-drift">
                  <DurationDrift
                    data={data.drift}
                    days={window.days}
                    onSelect={path ? setPicked : undefined}
                    selected={picked}
                  />
                </div>
              )}
            </div>
          )}
          {retries && (
            <div className="dagwick-rv-card">
              <RetryOutcomes data={data.retries} dagId={dagId} days={window.days} />
            </div>
          )}
        </>
      )}
    </section>
  );
}

function Head({ days }: { days: number }) {
  return (
    <div className="dagwick-rv-top">
      <h3 className="dagwick-rv-name">Run reliability</h3>
      <span className="dagwick-rv-sub">last {days} days · not part of the score</span>
    </div>
  );
}

/** Blocks the size of each section, so nothing jumps when the data arrives. */
function Skeleton() {
  return (
    <section className="dagwick-rv" aria-label="Run reliability" aria-busy="true">
      <Head days={WINDOW_DAYS} />
      <span className="dagwick-sr-only">Loading run reliability…</span>
      <div className="dagwick-rv-skel dagwick-rv-skel--strip" aria-hidden="true" />
      <div className="dagwick-rv-cols" aria-hidden="true">
        <div className="dagwick-rv-skel dagwick-rv-skel--chart" />
      </div>
      <div className="dagwick-rv-skel dagwick-rv-skel--table" aria-hidden="true" />
    </section>
  );
}
