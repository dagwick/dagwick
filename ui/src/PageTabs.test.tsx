import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { PageTabs, previewDagId, readView, tabsFor, writeView } from "./PageTabs";

const labels = (search: string) => tabsFor(search).map((t) => t.label);

describe("page tabs", () => {
  it("opens on the fleet, or on themes when asked", () => {
    expect(readView("")).toBe("fleet");
    expect(readView("?view=themes")).toBe("themes");
    expect(readView("?view=nonsense")).toBe("fleet");
  });

  it("keeps other parameters when the view changes", () => {
    expect(writeView("?owner=data", "themes")).toBe("?owner=data&view=themes");
    expect(writeView("?owner=data&view=themes", "fleet")).toBe("?owner=data");
  });
});

describe("the Run reliability tab prototype (#173)", () => {
  it("is off by default", () => {
    expect(labels("")).toEqual(["Fleet", "Themes"]);
    expect(labels("?view=themes&dag_id=etl")).toEqual(["Fleet", "Themes"]);
    expect(previewDagId("?dag_id=etl")).toBeNull();
  });

  it("needs both the view and a DAG", () => {
    expect(readView("?view=reliability")).toBe("fleet");
    expect(labels("?view=reliability")).toEqual(["Fleet", "Themes"]);
    expect(readView("?view=reliability&dag_id=etl%20daily")).toBe("reliability");
    expect(previewDagId("?view=reliability&dag_id=etl%20daily")).toBe("etl daily");
    expect(labels("?view=reliability&dag_id=etl")).toEqual(["Fleet", "Themes", "Run reliability"]);
  });

  it("draws the tab it is given as the current page", () => {
    const html = renderToStaticMarkup(
      <PageTabs view="reliability" onChange={() => {}} tabs={tabsFor("?view=reliability&dag_id=etl")} />,
    );
    expect(html).toContain('aria-current="page">Run reliability</button>');
  });
});
