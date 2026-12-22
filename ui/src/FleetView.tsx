import { type ReactNode, useEffect, useMemo, useState } from "react";

import { ACK_FILTER_LABEL, type AckFilter, matchesAck } from "./acks";
import { fetchFleet, fetchFleetReliability, useLoad } from "./api";
import { BRAND, VERSION } from "./brand";
import { DagLink, Empty, GradeBadge, Loading, Mascot, MiniRing, ScoreRing, brandEyebrow } from "./components";
import { Dropdown } from "./Dropdown";
import { SeasonEffects, SeasonGreeting } from "./SeasonEffects";
import { gradeFor, useThresholds } from "./grades";
import { csvFileName, download, fleetCsv } from "./csv";
import { type Scope, inScope, readScope, scopeLabel, scopeOptions, writeScope } from "./scope";
import { preloadSeason, useSeason } from "./useSeason";
import {
  FILTER_LEVELS,
  type FilterLevel,
  LEVEL_LABEL,
  byReliability,
  byTimeLost,
  levelTip,
  lostText,
  lostTip,
  summarise,
  summaryLine,
} from "./fleetReliability";
import { formatDuration } from "./reliability/parts";
import type { FleetDag, FleetReliability, Grade, ReliabilityLevelName } from "./types";

const GRADES: Grade[] = ["A", "B", "C", "D", "F"];
const GRADE_LABEL: Record<Grade, string> = { A: "Shining", B: "Steady", C: "Dim", D: "Flickering", F: "Out" };
const HEADLINE: Record<Grade, string> = {
  A: "The whole fleet is shining.",
  B: "The fleet burns steady.",
  C: "The fleet glows dimly.",
  D: "The fleet is flickering.",
  F: "The fleet has gone dark.",
};
/** The headline for a scope, after its name: "finance burns steady." */
const SCOPED: Record<Grade, string> = {
  A: "is shining.",
  B: "burns steady.",
  C: "glows dimly.",
  D: "is flickering.",
  F: "has gone dark.",
};
const SORTS = [
  { id: "worst", label: "Needs care" },
  { id: "best", label: "Healthiest" },
  { id: "name", label: "A–Z" },
  { id: "reliability", label: "Least reliable" },
  { id: "lost", label: "Most time lost" },
] as const;
type Sort = (typeof SORTS)[number]["id"];
/** The reliability sorts only make sense when the server sent reliability. */
const RELIABILITY_SORTS: Sort[] = ["reliability", "lost"];
/** The Sort menu's choices. */
export const sortOptions = (hasReliability: boolean) =>
  SORTS.filter((s) => hasReliability || !RELIABILITY_SORTS.includes(s.id)).map((s) => ({ name: s.id, label: s.label }));
const BY: Record<Sort, (a: FleetDag, b: FleetDag) => number> = {
  worst: (a, b) => a.score - b.score,
  best: (a, b) => b.score - a.score,
  name: (a, b) => a.dag_id.localeCompare(b.dag_id),
  reliability: byReliability,
  lost: byTimeLost,
};
/** Days the fleet's reliability covers (the server's window). */
const RELIABILITY_DAYS = 30;
const MAX_CHIPS = 3;
const MAX_COMMON = 6;

/** The fleet with each DAG's reliability, once that has loaded. */
export function withReliability(dags: FleetDag[], found?: Record<string, FleetReliability>): FleetDag[] {
  return found ? dags.map((d) => ({ ...d, reliability: found[d.dag_id] })) : dags;
}

export function FleetView() {
  const { data, error, reload } = useLoad((s) => fetchFleet(s), []);
  // After the scores, not beside them: on a slow database the two would compete, and the
  // page would wait for the part it doesn't need yet.
  const ready = Boolean(data?.dags.length);
  const reliability = useLoad(
    (s) => (ready ? fetchFleetReliability(s) : Promise.resolve(undefined)),
    [ready],
  );
  useEffect(preloadSeason, []); // alongside the fleet, not after it
  const found = reliability.data?.dags;
  const dags = useMemo(() => withReliability(data?.dags ?? [], found), [data, found]);
  if (error)
    return (
      <Empty
        title="Couldn't load the fleet"
        body={error}
        action={
          <button
            className="dagwick-btn"
            onClick={reload}
          >
            Try again
          </button>
        }
      />
    );
  if (!data) return <Loading label="Checking every DAG…" />;
  if (dags.length === 0)
    return <Empty title="No DAGs yet" body="Once Airflow parses a DAG you can read, it shows up here." />;
  return <Fleet dags={dags} truncated={data.truncated} pending={!found && !reliability.error} />;
}

/** The drill-down filters, which only narrow the list (the scope is applied before). */
export interface RowFilters {
  query?: string;
  grade?: Grade;
  issue?: string;
  level?: FilterLevel;
  ack?: AckFilter;
}

/** The rows the list shows, and the CSV holds: the DAGs that pass every filter, sorted. */
export function fleetRows(dags: FleetDag[], filters: RowFilters, sort: Sort = "worst"): FleetDag[] {
  const q = (filters.query ?? "").trim().toLowerCase();
  const { grade, issue, level, ack } = filters;
  return dags
    .filter(
      (d) =>
        (!grade || d.grade === grade) &&
        (!issue || d.issues.some((i) => i.id === issue)) &&
        (!level || d.reliability?.level === level) &&
        matchesAck(d, ack) &&
        (!q || d.dag_id.toLowerCase().includes(q) || d.owners.toLowerCase().includes(q)),
    )
    .sort(BY[sort]);
}

/**
 * The fleet page for a list already loaded (exported for tests; `ack` is the ack filter it opens with).
 * `pending`: the DAGs' reliability is still loading, so its columns are drawn empty.
 */
export function Fleet({
  dags: fleet,
  truncated,
  pending = false,
  ack: initialAck,
}: {
  dags: FleetDag[];
  truncated: boolean;
  pending?: boolean;
  ack?: AckFilter;
}) {
  const seasonState = useSeason();
  const season = seasonState.season;
  const [query, setQuery] = useState("");
  const [grade, setGrade] = useState<Grade>();
  const [issue, setIssue] = useState<{ id: string; title: string }>();
  const [level, setLevel] = useState<FilterLevel>();
  const [ack, setAck] = useState<AckFilter | undefined>(initialAck);
  const [sort, setSort] = useState<Sort>("worst");
  const [scope, setScopeState] = useState<Scope>(() => readScope(window.location.search));

  // Owner and tag set the scope: everything on the page describes those DAGs.
  // Grade and issue are drill-downs: they only narrow the list.
  const setScope = (next: Scope) => {
    setScopeState(next);
    setGrade(undefined);
    setIssue(undefined);
    setLevel(undefined);
    setAck(undefined);
    const { pathname, search, hash } = window.location;
    window.history.replaceState(window.history.state, "", pathname + writeScope(search, next) + hash);
  };
  // Each field only suggests what fits the other one, so a pick never leads to an empty page.
  const { owners: ownerOptions, tags: tagOptions } = useMemo(() => scopeOptions(fleet, scope), [fleet, scope]);
  const dags = useMemo(() => fleet.filter((d) => inScope(d, scope)), [fleet, scope]);
  const label = scopeLabel(scope);
  const reliability = useMemo(() => summarise(dags), [dags]);
  // Older servers, or a reliability read that failed: the page looks as it did before.
  const hasReliability = reliability.known > 0;
  const sorts = sortOptions(hasReliability);
  const showReliability = hasReliability || pending; // its space is kept, so nothing jumps

  const avg = dags.reduce((s, d) => s + d.score, 0) / dags.length;
  const thresholds = useThresholds();
  const avgGrade = gradeFor(avg, thresholds);
  const dist = useMemo(
    () => Object.fromEntries(GRADES.map((g) => [g, dags.filter((d) => d.grade === g).length])) as Record<Grade, number>,
    [dags],
  );
  const healthy = dist.A + dist.B;
  const acknowledged = dags.reduce((s, d) => s + (d.counts.ack ?? 0), 0);
  const expiredAcks = dags.reduce((s, d) => s + (d.expired_acks ?? 0), 0);
  const needsCare = dags.length - healthy;

  const common = useMemo(() => {
    const by = new Map<string, { id: string; title: string; dags: number; fails: number }>();
    for (const d of dags)
      for (const i of d.issues) {
        const v = by.get(i.id) ?? { id: i.id, title: i.title, dags: 0, fails: 0 };
        v.dags += 1;
        if (i.status === "fail") v.fails += 1;
        by.set(i.id, v);
      }
    return [...by.values()].sort((a, b) => b.dags - a.dags || b.fails - a.fails).slice(0, MAX_COMMON);
  }, [dags]);

  const rows = useMemo(
    () => fleetRows(dags, { query, grade, issue: issue?.id, level, ack }, sort),
    [dags, query, grade, issue, level, ack, sort],
  );
  const toggleAck = (next: AckFilter) => setAck(ack === next ? undefined : next);

  const filtered = Boolean(grade || issue || level || ack || query.trim());

  if (dags.length === 0)
    return (
      <>
        <Empty
          title={`No DAGs for ${label}`}
          body="Nothing you can see matches this owner and tag. The link may be old, or the DAGs may have moved."
          action={
            <button className="dagwick-btn" onClick={() => setScope({})}>
              Show all DAGs
            </button>
          }
        />
      </>
    );

  return (
    <>
      <section
        className={`dagwick-hero dagwick-grade-${avgGrade}${season ? ` dagwick-season dagwick-season-${season.id}` : ""}`}
      >
        <SeasonEffects season={season} />
        <Mascot grade={avgGrade} season={season?.id} />
        <div className="dagwick-hero-text">
          <SeasonGreeting state={seasonState} />
          {brandEyebrow("Fleet health")}
          <h2 className="dagwick-dag">{label ?? "All DAGs"}</h2>
          <p className="dagwick-headline">
            {label ? `${label} ${SCOPED[avgGrade]}` : HEADLINE[avgGrade]}{" "}
            {needsCare === 0
              ? "Every DAG is healthy."
              : `${needsCare} of ${dags.length} ${dags.length === 1 ? "DAG needs" : "DAGs need"} care.`}
          </p>
          <div className="dagwick-stats">
            <Stat value={dags.length} label="DAGs" />
            <Stat value={(Math.floor(avg * 10) / 10).toFixed(1)} label="average score" />
            <Stat value={needsCare} label="need care (C–F)" tone={needsCare ? "fail" : undefined} />
            <Stat value={healthy} label="healthy (A–B)" tone={healthy ? "pass" : undefined} />
            {acknowledged > 0 && (
              <Stat
                value={acknowledged}
                label="acknowledged"
                active={ack === "acknowledged"}
                onClick={() => toggleAck("acknowledged")}
                tip="Show only the DAGs that acknowledge a check"
              />
            )}
            {expiredAcks > 0 && (
              <Stat
                value={expiredAcks}
                label={expiredAcks === 1 ? "ack expired" : "acks expired"}
                tone="fail"
                active={ack === "expired"}
                onClick={() => toggleAck("expired")}
                tip="Show only the DAGs with an ack that has expired"
              />
            )}
          </div>
        </div>
        <div className="dagwick-hero-side">
          <ScoreRing score={avg} grade={avgGrade} />
          <span className="dagwick-muted dagwick-ring-caption">{label ? "average" : "fleet average"}</span>
        </div>
      </section>

      <section className="dagwick-grades" aria-label="Filter by grade">
        {GRADES.map((g) => {
          const n = dist[g];
          const active = grade === g;
          return (
            <button
              key={g}
              className={`dagwick-gcard dagwick-gcard--${g}${active ? " is-active" : ""}${grade && !active ? " is-dim" : ""}`}
              disabled={n === 0}
              onClick={() => setGrade(active ? undefined : g)}
              aria-pressed={active}
            >
              <GradeBadge grade={g} size="lg" />
              <div className="dagwick-gcard-text">
                <span className="dagwick-gcard-n">{n}</span>
                <span className="dagwick-muted">{GRADE_LABEL[g]}</span>
              </div>
              <div className="dagwick-gcard-bar">
                <div style={{ width: `${(n / dags.length) * 100}%` }} />
              </div>
            </button>
          );
        })}
      </section>

      {showReliability && (
        <ReliabilitySummary summary={reliability} level={level} onLevel={setLevel} pending={pending} />
      )}

      <div className="dagwick-fleet-grid">
        <section className={`dagwick-list${showReliability ? " dagwick-list--rv" : ""}`}>
          <div className="dagwick-toolbar">
            <div className="dagwick-search-wrap">
              <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
                <circle cx="11" cy="11" r="7" fill="none" stroke="currentColor" strokeWidth="2" />
                <path d="M20 20l-4-4" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
              </svg>
              <input
                className="dagwick-search"
                type="search"
                placeholder="Search DAGs"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                aria-label="Search DAGs"
              />
            </div>
            <Dropdown
              label="Filter by owner"
              all="All owners"
              empty="No owners"
              options={ownerOptions}
              value={scope.owner}
              onChange={(owner) => setScope({ ...scope, owner })}
            />
            <Dropdown
              label="Filter by tag"
              all="All tags"
              empty="No tags"
              options={tagOptions}
              value={scope.tag}
              onChange={(tag) => setScope({ ...scope, tag })}
            />
            <Dropdown
              label="Sort"
              prefix="Sort"
              options={sorts}
              value={sort}
              onChange={(s) => s && setSort(s as Sort)}
            />
            <button
              className="dagwick-btn dagwick-csv"
              onClick={() => download(csvFileName(), fleetCsv(rows))}
              disabled={rows.length === 0 || pending}
              title={pending ? "Run reliability is still loading" : filtered || label ? "Download the DAGs shown, as CSV" : "Download every DAG, as CSV"}
            >
              Download CSV
            </button>
          </div>
          {filtered && (
            <div className="dagwick-filters">
              <span className="dagwick-muted">
                {rows.length} of {dags.length} DAGs
              </span>
              {grade && <FilterChip onClear={() => setGrade(undefined)}>Grade {grade}</FilterChip>}
              {issue && <FilterChip onClear={() => setIssue(undefined)}>{issue.title}</FilterChip>}
              {level && <FilterChip onClear={() => setLevel(undefined)}>{LEVEL_LABEL[level]}</FilterChip>}
              {ack && <FilterChip onClear={() => setAck(undefined)}>{ACK_FILTER_LABEL[ack]}</FilterChip>}
              {query.trim() && <FilterChip onClear={() => setQuery("")}>“{query.trim()}”</FilterChip>}
            </div>
          )}
          {rows.length === 0 ? (
            <div className="dagwick-clear">No DAG matches.</div>
          ) : (
            <>
              {showReliability && (
                <div className="dagwick-rows-head" aria-hidden="true">
                  <span />
                  <span>DAG</span>
                  <span>Reliability</span>
                  <span>Time lost ({RELIABILITY_DAYS} d)</span>
                </div>
              )}
              <ul className="dagwick-rows">
                {rows.map((d) => (
                  <li key={d.dag_id}>
                    <DagLink dagId={d.dag_id} className={`dagwick-row dagwick-row--${d.grade}`}>
                      <MiniRing score={d.score} grade={d.grade} />
                      <div className="dagwick-row-main">
                        <div className="dagwick-row-title">
                          <span className="dagwick-row-name">{d.dag_id}</span>
                          {d.is_paused && <span className="dagwick-tag">paused</span>}
                        </div>
                        <div className="dagwick-row-sub dagwick-muted">
                          {d.owners && <span>{d.owners}</span>}
                          <span>
                            {d.counts.fail + d.counts.warn === 0
                              ? "All checks passing"
                              : `${d.counts.fail} failing · ${d.counts.warn} to improve`}
                          </span>
                          {d.counts.ack > 0 && <span>{d.counts.ack} acknowledged</span>}
                          {(d.expired_acks ?? 0) > 0 && (
                            <span className="dagwick-health-low">
                              {d.expired_acks} {d.expired_acks === 1 ? "ack" : "acks"} expired
                            </span>
                          )}
                          {d.health && d.health.runs > 0 && d.health.success_rate !== null && (
                            <span className={d.health.success_rate < 90 ? "dagwick-health-low" : undefined}>
                              {d.health.success_rate}% of {d.health.runs} runs succeeded
                            </span>
                          )}
                        </div>
                        {d.issues.length > 0 && (
                          <div className="dagwick-row-issues">
                            {d.issues.slice(0, MAX_CHIPS).map((i) => (
                              <span key={i.id} className={`dagwick-ichip dagwick-ichip--${i.status}`}>
                                {i.title}
                              </span>
                            ))}
                            {d.issues.length > MAX_CHIPS && (
                              <span className="dagwick-ichip dagwick-ichip--more">+{d.issues.length - MAX_CHIPS}</span>
                            )}
                          </div>
                        )}
                      </div>
                      {showReliability && <RowReliability dag={d} pending={pending} />}
                      <GradeBadge grade={d.grade} />
                      <span className="dagwick-row-go" aria-hidden="true">
                        ›
                      </span>
                    </DagLink>
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>

        <aside className="dagwick-side">
          <div className="dagwick-side-card">
            <h3 className="dagwick-side-title">Most common issues{label ? ` · ${label}` : ""}</h3>
            {common.length === 0 ? (
              <p className="dagwick-muted dagwick-side-empty">No issues anywhere. ✨</p>
            ) : (
              <ul className="dagwick-common">
                {common.map((c) => {
                  const active = issue?.id === c.id;
                  return (
                    <li key={c.id}>
                      <button
                        className={`dagwick-common-item${active ? " is-active" : ""}`}
                        onClick={() => setIssue(active ? undefined : { id: c.id, title: c.title })}
                        aria-pressed={active}
                      >
                        <div className="dagwick-common-head">
                          <span>{c.title}</span>
                          <span className="dagwick-muted">
                            {c.dags}/{dags.length}
                          </span>
                        </div>
                        <div className="dagwick-bar">
                          <div
                            className="dagwick-bar-fill"
                            style={{
                              width: `${(c.dags / dags.length) * 100}%`,
                              background: c.fails >= c.dags / 2 ? "var(--dagwick-fail)" : "var(--dagwick-warn)",
                            }}
                          />
                        </div>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
            <p className="dagwick-side-hint dagwick-muted">Click an issue to see which DAGs have it.</p>
          </div>
        </aside>
        <footer className="dagwick-foot dagwick-muted">
          {truncated ? `Showing the first ${fleet.length} DAGs. ` : ""}Grades are based on each DAG's latest version
          (and recent runs, for the sensor and late-run checks). Success rates, reliability and time lost aren't graded.
          · {BRAND} {VERSION}
        </footer>
      </div>
    </>
  );
}

/** A hero figure; with `onClick` it is a filter toggle (the ack stats). */
export function Stat({
  value,
  label,
  tone,
  active,
  onClick,
  tip,
}: {
  value: ReactNode;
  label: string;
  tone?: "pass" | "fail";
  active?: boolean;
  onClick?: () => void;
  tip?: string;
}) {
  const className = `dagwick-stat${tone ? ` dagwick-stat--${tone}` : ""}`;
  const body = (
    <>
      <span className="dagwick-stat-value">{value}</span>
      <span className="dagwick-stat-label">{label}</span>
    </>
  );
  if (!onClick) return <div className={className}>{body}</div>;
  return (
    <button
      type="button"
      className={`${className} dagwick-stat--filter${active ? " is-active" : ""}`}
      onClick={onClick}
      aria-pressed={Boolean(active)}
      title={tip}
    >
      {body}
    </button>
  );
}

/** Where the fleet is bleeding: levels as filter chips, time lost, and the DAGs that lost the most. */
export function ReliabilitySummary({
  summary,
  level,
  onLevel,
  pending = false,
}: {
  summary: ReturnType<typeof summarise>;
  level?: FilterLevel;
  onLevel: (level?: FilterLevel) => void;
  pending?: boolean;
}) {
  return (
    <section className="dagwick-frv" aria-label="Run reliability" aria-busy={pending}>
      <div className="dagwick-frv-text">
        <p className="dagwick-frv-line">
          <span className="dagwick-frv-title">Run reliability</span>{" "}
          {pending ? (
            <span className="dagwick-muted" role="status">
              Reading the last {RELIABILITY_DAYS} days of runs…
            </span>
          ) : (
            summaryLine(summary, RELIABILITY_DAYS)
          )}
        </p>
        {summary.top.length > 0 && (
          <p className="dagwick-frv-top dagwick-muted">
            Most time lost:{" "}
            {summary.top.map((t, i) => (
              <span key={t.dagId}>
                {i > 0 && " · "}
                <DagLink dagId={t.dagId} className="dagwick-frv-dag">
                  {t.dagId}
                </DagLink>{" "}
                <span className="dagwick-num">{formatDuration(t.seconds)}</span>
              </span>
            ))}
          </p>
        )}
      </div>
      <div className="dagwick-frv-chips" role="group" aria-label="Filter by reliability">
        {FILTER_LEVELS.map((l) => {
          const n = summary.counts[l];
          const active = level === l;
          return (
            <button
              key={l}
              className={`dagwick-frv-chip${active ? " is-active" : ""}`}
              disabled={n === 0 && !active}
              onClick={() => onLevel(active ? undefined : l)}
              aria-pressed={active}
            >
              <LevelMark level={l} />
              {LEVEL_LABEL[l]} <span className="dagwick-num dagwick-muted">{pending ? "…" : n}</span>
            </button>
          );
        })}
      </div>
    </section>
  );
}

/** Shape and colour together: a green dot, an amber dot, a red square, a hollow ring when unknown. */
export function LevelMark({ level }: { level: ReliabilityLevelName }) {
  return (
    <svg
      className={`dagwick-lmark dagwick-lmark--${level}`}
      width="10"
      height="10"
      viewBox="0 0 10 10"
      aria-hidden="true"
    >
      {level === "unreliable" ? (
        <rect x="1" y="1" width="8" height="8" rx="1" />
      ) : level === "not_enough_runs" ? (
        <circle cx="5" cy="5" r="3.5" fill="none" strokeWidth="1.5" />
      ) : (
        <circle cx="5" cy="5" r="4" />
      )}
    </svg>
  );
}

/** The row's Reliability and Time lost cells. Tooltips use title: the row is a link, so nothing inside may take focus. */
export function RowReliability({ dag, pending = false }: { dag: FleetDag; pending?: boolean }) {
  if (pending)
    return (
      <span className="dagwick-row-rv" aria-hidden="true">
        <span className="dagwick-row-level dagwick-muted">…</span>
        <span className="dagwick-row-lost dagwick-muted">…</span>
      </span>
    );
  const r = dag.reliability;
  const lost = lostText(dag);
  return (
    <span className="dagwick-row-rv">
      <span className="dagwick-row-level" title={r ? levelTip(dag) : "Reliability couldn't be read for this DAG"}>
        {r ? (
          <>
            <LevelMark level={r.level} />
            <span>{LEVEL_LABEL[r.level]}</span>
          </>
        ) : (
          <span className="dagwick-muted">–</span>
        )}
      </span>
      <span className="dagwick-row-lost dagwick-num" title={lostTip(dag)}>
        <span className="dagwick-sr-only">Time lost in {RELIABILITY_DAYS} days: </span>
        {lost}
        {lost !== "–" && (
          <span className="dagwick-row-lost-unit dagwick-muted" aria-hidden="true">
            {" "}
            lost
          </span>
        )}
      </span>
    </span>
  );
}

function FilterChip({ children, onClear }: { children: ReactNode; onClear: () => void }) {
  return (
    <button className="dagwick-fchip" onClick={onClear} aria-label="Remove filter">
      {children} <span aria-hidden="true">✕</span>
    </button>
  );
}
