import { type ReactNode, useId } from "react";

/**
 * Shared pieces of the Run reliability panel (#165, #173).
 *
 * Design rules, for every section:
 * - Three status colours only: green for success (or a recovered task), amber for a
 *   retry (always a round dot, `RetryDot`) and for waiting (always a hatch,
 *   `QueueHatch`), red for a failure (always a square, `FailMark`, or ✕). Everything
 *   else is neutral: the text colour for what matters (the critical path), greys for
 *   context.
 * - Shape plus colour, never colour alone: a dot, a square, a hatch or a word.
 * - Numbers use tabular figures; durations are written 39s, 5m 20s, 1h 05m
 *   (`formatDuration`, `Duration`).
 * - Text: a title and a subtitle (`SectionHead`), at most one takeaway line per
 *   section. Detail goes in tooltips (`Tooltip`).
 * - Charts are inline SVG built with the tokens in styles.ts, in light and dark: no
 *   chart library. Each has an aria-label summary and a visually hidden table.
 */

const pad = (n: number) => String(n).padStart(2, "0");

/** Durations as the panel writes them: 39s, 5m 20s, 1h 05m. */
export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${pad(s % 60)}s`;
  return `${Math.floor(s / 3600)}h ${pad(Math.floor((s % 3600) / 60))}m`;
}

/** A duration in tabular figures, so columns of them line up. */
export function Duration({ seconds, estimated = false }: { seconds: number; estimated?: boolean }) {
  return <span className="dagwick-num">{`${estimated ? "~" : ""}${formatDuration(seconds)}`}</span>;
}

/** A long task id cut in the middle, so the group and the task's own name both show. */
export function middleTruncate(text: string, max = 32): string {
  if (text.length <= max) return text;
  const head = Math.ceil((max - 1) / 2);
  const tail = Math.floor((max - 1) / 2);
  return `${text.slice(0, head)}…${text.slice(text.length - tail)}`;
}

/** Text with `task names` in backticks, shown as code. */
export function withCode(text: string): ReactNode[] {
  return text.split("`").map((part, i) => (i % 2 ? <code key={i}>{part}</code> : part));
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

/** A retry: always an amber round dot. */
export function RetryDot({ size = 10 }: { size?: number }) {
  return (
    <svg className="dagwick-mark" width={size} height={size} aria-hidden="true" focusable="false">
      <circle cx={size / 2} cy={size / 2} r={size / 2 - 1} className="dagwick-mark--retry" />
    </svg>
  );
}

/** A failure: always a red square. */
export function FailMark({ size = 10 }: { size?: number }) {
  return (
    <svg className="dagwick-mark" width={size} height={size} aria-hidden="true" focusable="false">
      <rect x="1" y="1" width={size - 2} height={size - 2} rx="1" className="dagwick-mark--fail" />
    </svg>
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

/**
 * Hover or keyboard focus shows the tooltip; screen readers get the same text through
 * aria-describedby. `label` is what the focusable element is called.
 */
export function Tooltip({ tip, label, children }: { tip: ReactNode; label: string; children: ReactNode }) {
  const id = svgId(useId(), "tip");
  return (
    <span className="dagwick-rl-has-tip" tabIndex={0} aria-describedby={id} aria-label={label}>
      {children}
      <span className="dagwick-rl-tip" role="tooltip" id={id}>
        {tip}
      </span>
    </span>
  );
}

/** A section's title (13 px, semibold) with its muted subtitle on the right. */
export function SectionHead({ title, subtitle }: { title: string; subtitle?: ReactNode }) {
  return (
    <div className="dagwick-rv-head">
      <h4 className="dagwick-rv-title">{title}</h4>
      {subtitle && <span className="dagwick-rv-sub">{subtitle}</span>}
    </div>
  );
}
