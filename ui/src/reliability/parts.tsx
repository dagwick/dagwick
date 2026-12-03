/**
 * Shared pieces of the Run reliability panel (#165, #173): how durations are written,
 * how long names are cut, and the marks every section uses. Design rules: green for
 * success, amber for a retry (always a round dot) and for waiting (always a hatch), red
 * for a failure (a square or bar); everything else neutral. Never colour alone.
 */

const pad = (n: number) => String(n).padStart(2, "0");

/** Durations as the panel writes them: 39s, 5m 20s, 1h 05m. */
export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${pad(s % 60)}s`;
  return `${Math.floor(s / 3600)}h ${pad(Math.floor((s % 3600) / 60))}m`;
}

/** A long task id cut in the middle, so the group and the task's own name both show. */
export function middleTruncate(text: string, max = 32): string {
  if (text.length <= max) return text;
  const head = Math.ceil((max - 1) / 2);
  const tail = Math.floor((max - 1) / 2);
  return `${text.slice(0, head)}…${text.slice(text.length - tail)}`;
}

/** An id for an SVG pattern, from React's useId (whose characters `url(#…)` can't take). */
export const svgId = (reactId: string, name: string) => `dagwick-${name}-${reactId.replace(/[^a-zA-Z0-9_-]/g, "")}`;

/** The amber hatch drawn over time spent waiting. */
export function QueueHatch({ id }: { id: string }) {
  return (
    <pattern id={id} width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
      <rect width="6" height="6" className="dagwick-hatch-bg" />
      <line x1="0" y1="0" x2="0" y2="6" className="dagwick-hatch-line" />
    </pattern>
  );
}

/** A small swatch for a legend: a bar, a hatch, a retry dot or a failure. */
export function Swatch({ kind, hatch }: { kind: "critical" | "parallel" | "waiting" | "retry" | "failed"; hatch?: string }) {
  return (
    <svg className="dagwick-swatch" width="16" height="10" aria-hidden="true" focusable="false">
      {kind === "retry" ? (
        <circle cx="8" cy="5" r="3.5" className="dagwick-cp-retry" />
      ) : (
        <rect
          y="1"
          width="16"
          height="8"
          rx="1.5"
          className={
            kind === "waiting"
              ? "dagwick-cp-wait"
              : kind === "failed"
                ? "dagwick-cp-fail"
                : kind === "critical"
                  ? "dagwick-cp-bar dagwick-cp-bar--critical"
                  : "dagwick-cp-bar"
          }
          fill={kind === "waiting" && hatch ? `url(#${hatch})` : undefined}
        />
      )}
    </svg>
  );
}
