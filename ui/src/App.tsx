import { useState } from "react";

import { DagView } from "./DagView";
import { FleetView } from "./FleetView";
import { PageTabs, previewDagId, readView, tabsFor } from "./PageTabs";
import { ReliabilityView } from "./reliability/ReliabilityView";
import { ThemesView } from "./ThemesView";
import { STYLES } from "./styles";
import type { PluginProps } from "./types";

/** One bundle, two places: the DAG tab (Airflow passes dagId) and the fleet page (no dagId). */
export function App({ dagId }: PluginProps) {
  return (
    <div className="dagwick">
      <style>{STYLES}</style>
      {dagId ? <DagView key={dagId} dagId={dagId} /> : <NavPage />}
    </div>
  );
}

/** The sidebar page: tabs like Airflow's own "Dags | Dag Runs | Task Instances". */
function NavPage() {
  const [view, setView] = useState(() => readView(window.location.search));
  // The Run reliability tab is a prototype (#173): only listed when the URL asks for it.
  const [preview] = useState(() => previewDagId(window.location.search));
  return (
    <div className="dagwick-navpage">
      <PageTabs view={view} onChange={setView} tabs={tabsFor(window.location.search)} />
      {view === "themes" ? (
        <ThemesView />
      ) : view === "reliability" && preview ? (
        <ReliabilityView dagId={preview} />
      ) : (
        <FleetView />
      )}
    </div>
  );
}
