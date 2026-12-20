import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// No browser in these tests: the requests build their URLs against the base URI.
(globalThis as { document?: unknown }).document ??= { baseURI: "http://airflow.test/" };

const asked: string[] = [];

beforeEach(() => {
  asked.length = 0;
  vi.resetModules(); // each test starts with nothing requested yet
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: URL) => {
      asked.push(url.pathname);
      return { ok: true, json: async () => (url.pathname.endsWith("/themes") ? [] : { seasonal_moods: "auto" }) };
    }),
  );
});

afterEach(() => vi.unstubAllGlobals());

describe("preloadSeason", () => {
  it("asks for the themes and the settings at once", async () => {
    const { preloadSeason } = await import("./useSeason");
    preloadSeason();
    expect(asked.sort()).toEqual(["/dagwick/api/config", "/dagwick/api/themes"]);
  });

  it("shares its requests with the page that uses them later", async () => {
    const { preloadSeason } = await import("./useSeason");
    const { loadConfig } = await import("./api");
    preloadSeason();
    preloadSeason();
    await expect(loadConfig()).resolves.toEqual({ seasonal_moods: "auto" });
    expect(asked).toHaveLength(2); // one each, however many callers
  });

  it("never throws when the server can't be reached", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("offline");
      }),
    );
    const { preloadSeason } = await import("./useSeason");
    expect(() => preloadSeason()).not.toThrow();
    await new Promise((r) => setTimeout(r)); // let the failed requests settle unhandled-free
  });
});
