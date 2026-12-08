export type View = "fleet" | "themes" | "reliability";

const TABS: { id: View; label: string }[] = [
  { id: "fleet", label: "Fleet" },
  { id: "themes", label: "Themes" },
];

/**
 * Prototype (#173): Run reliability as its own tab, to show the panel works outside
 * the DAG tab. Off by default: it is listed only when the URL asks for it with
 * `?view=reliability&dag_id=…`, and nothing links there yet. The endpoint checks the
 * user may read that DAG, as it does on the DAG tab.
 */
export function previewDagId(search: string): string | null {
  const params = new URLSearchParams(search);
  const dagId = params.get("dag_id");
  return params.get("view") === "reliability" && dagId ? dagId : null;
}

export function readView(search: string): View {
  const view = new URLSearchParams(search).get("view");
  if (view === "themes") return "themes";
  return previewDagId(search) ? "reliability" : "fleet";
}

/** The tabs to show: Fleet and Themes, plus the reliability prototype when the URL asks for it. */
export function tabsFor(search: string): { id: View; label: string }[] {
  return previewDagId(search) ? [...TABS, { id: "reliability", label: "Run reliability" }] : TABS;
}

/** The query string with the view, keeping every other parameter (fleet is the default). */
export function writeView(search: string, view: View): string {
  const params = new URLSearchParams(search);
  if (view === "fleet") params.delete("view");
  else params.set("view", view);
  const out = params.toString();
  return out ? `?${out}` : "";
}

/** Page tabs in the style of Airflow's own "Dags | Dag Runs | Task Instances". */
export function PageTabs({
  view,
  onChange,
  tabs = TABS,
}: {
  view: View;
  onChange: (view: View) => void;
  tabs?: { id: View; label: string }[];
}) {
  const pick = (next: View) => {
    const { pathname, search, hash } = window.location;
    window.history.replaceState(window.history.state, "", pathname + writeView(search, next) + hash);
    onChange(next);
  };
  return (
    <nav className="dagwick-pagetabs" aria-label="Dagwick pages">
      {tabs.map((t) => (
        <button
          key={t.id}
          type="button"
          className={`dagwick-pagetab${view === t.id ? " is-active" : ""}`}
          aria-current={view === t.id ? "page" : undefined}
          onClick={() => pick(t.id)}
        >
          {t.label}
        </button>
      ))}
    </nav>
  );
}
