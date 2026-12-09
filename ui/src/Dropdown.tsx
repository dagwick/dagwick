import { type KeyboardEvent, useEffect, useId, useRef, useState } from "react";

import { navIndex, typeAhead } from "./scope";

const TYPE_AHEAD_MS = 700;

/** One choice: `name` is the value, `label` (default: the name) is what it reads. */
export interface DropdownOption {
  name: string;
  label?: string;
  count?: number;
}

/**
 * A dropdown that looks like the native one when closed, with a styled list when open.
 * Keyboard: Enter/Space/↓ opens, ↑/↓ Home End PgUp PgDn move, letters jump to a match,
 * Enter picks, Esc closes. With `all` it is a filter: the first row ("All …") clears it,
 * and so does the × shown in the box while a value is picked. Without `all` one option
 * is always picked (a sort), and `prefix` names it in the box ("Sort: Needs care").
 */
export function Dropdown({
  label,
  all,
  empty,
  prefix,
  options,
  value,
  onChange,
}: {
  label: string;
  all?: string;
  /** Shown, greyed out, when there is nothing to pick (the filter stays in place). */
  empty?: string;
  /** Shown before the value in the box, for sighted users; `label` already names it for screen readers. */
  prefix?: string;
  options: DropdownOption[];
  value?: string;
  onChange: (value: string | undefined) => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const typed = useRef({ text: "", at: 0 });

  const filter = all !== undefined;
  // Keep the current value listed even if it matches nothing (an old link).
  const known =
    filter && value && !options.some((o) => o.name === value) ? [{ name: value, count: 0 }, ...options] : options;
  const rows = [
    ...(filter ? [{ name: "", label: all, count: undefined }] : []),
    ...known.map((o) => ({ ...o, label: o.label ?? o.name })),
  ];
  const selected = Math.max(0, rows.findIndex((r) => r.name === (value ?? "")));
  const nothing = rows.length === (filter ? 1 : 0);
  const set = filter && Boolean(value);

  const show = () => {
    setActive(selected);
    setOpen(true);
  };
  const close = (refocus = true) => {
    setOpen(false);
    if (refocus) button.current?.focus();
  };
  const choose = (i: number) => {
    close();
    onChange(rows[i].name || undefined);
  };

  useEffect(() => {
    if (!open) return;
    list.current?.focus();
    const outside = (e: MouseEvent) => !root.current?.contains(e.target as Node) && setOpen(false);
    document.addEventListener("mousedown", outside);
    return () => document.removeEventListener("mousedown", outside);
  }, [open]);
  useEffect(() => {
    if (open) list.current?.querySelector(`[data-i="${active}"]`)?.scrollIntoView({ block: "nearest" });
  }, [open, active]);

  const jump = (key: string) => {
    const now = Date.now();
    typed.current = { text: (now - typed.current.at < TYPE_AHEAD_MS ? typed.current.text : "") + key, at: now };
    const at = typeAhead(rows.map((r) => r.label), typed.current.text, active);
    if (at !== undefined) setActive(at);
  };

  const onButtonKey = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (["ArrowDown", "ArrowUp", "Enter", " "].includes(e.key)) {
      e.preventDefault();
      show();
    }
  };
  const onListKey = (e: KeyboardEvent<HTMLUListElement>) => {
    const to = navIndex(e.key, active, rows.length);
    if (to !== undefined) {
      e.preventDefault();
      setActive(to);
    } else if (e.key === "Enter" || (e.key === " " && !typed.current.text)) {
      e.preventDefault();
      choose(active);
    } else if (e.key === "Escape") {
      e.preventDefault();
      close();
    } else if (e.key === "Tab") {
      close(false);
    } else if (e.key.length === 1 && !e.metaKey && !e.ctrlKey && !e.altKey) {
      e.preventDefault();
      jump(e.key);
    }
  };

  return (
    <div className="dagwick-dd" ref={root}>
      <span id={`${id}-label`} className="dagwick-sr-only">
        {label}
      </span>
      <button
        ref={button}
        id={`${id}-button`}
        type="button"
        className={`dagwick-select${set ? " is-set" : ""}`}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-labelledby={`${id}-label ${id}-button`}
        disabled={nothing}
        onClick={() => (open ? close() : show())}
        onKeyDown={onButtonKey}
      >
        <span className="dagwick-dd-value">
          {prefix && (
            <span className="dagwick-dd-prefix" aria-hidden="true">
              {prefix}:{" "}
            </span>
          )}
          {value ? rows[selected].label : nothing ? empty : all}
        </span>
      </button>
      {set && (
        <button
          type="button"
          className="dagwick-dd-clear"
          aria-label={`Clear: ${all}`}
          title={all}
          onClick={() => {
            setOpen(false);
            onChange(undefined);
            button.current?.focus();
          }}
        >
          <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true">
            <path d="M3 3l6 6M9 3l-6 6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
          </svg>
        </button>
      )}
      {open && (
        <ul
          ref={list}
          className="dagwick-dd-list"
          role="listbox"
          tabIndex={-1}
          aria-labelledby={`${id}-label`}
          aria-activedescendant={`${id}-opt-${active}`}
          onKeyDown={onListKey}
          onBlur={(e) => !root.current?.contains(e.relatedTarget as Node) && setOpen(false)}
        >
          {rows.map((r, i) => [
            <li
              key={r.name || "__all"}
              id={`${id}-opt-${i}`}
              data-i={i}
              role="option"
              aria-selected={i === selected}
              className={`dagwick-dd-opt${i === active ? " is-active" : ""}`}
              onMouseMove={() => i !== active && setActive(i)}
              onClick={() => choose(i)}
            >
              <span className="dagwick-dd-check" aria-hidden="true">
                {i === selected ? "✓" : ""}
              </span>
              <span className="dagwick-dd-name">{r.label}</span>
              {r.count !== undefined && <span className="dagwick-dd-count">{r.count}</span>}
            </li>,
            filter && i === 0 && rows.length > 1 && <li key="__sep" className="dagwick-dd-sep" role="presentation" />,
          ])}
        </ul>
      )}
    </div>
  );
}
