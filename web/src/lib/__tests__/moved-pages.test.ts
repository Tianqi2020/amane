import { describe, expect, it } from "vitest";
import { MOVED_PAGES, movedTo } from "@/lib/moved-pages";

type Search = Record<string, unknown>;

describe("movedTo: 旧地址一步到新位置", () => {
  it.each<[string, Search, string, Search]>([
    ["/logs", {}, "/system", { tab: "logs" }],
    ["/logs", { level: "error" }, "/system", { tab: "logs", level: "error" }],
    ["/logs/", {}, "/system", { tab: "logs" }],
    ["/network", {}, "/system", { tab: "network" }],
    ["/schedules", {}, "/tasks", { tab: "schedules" }],
    ["/lineage", { run: "barred" }, "/data", { tab: "lineage", run: "barred" }],
    // 旧参数里碰巧有同名的 tab: 以新位置的分页为准.
    ["/lineage", { tab: "x" }, "/data", { tab: "lineage" }],
    ["/system", { tab: "data" }, "/data", {}],
    [
      "/system",
      { tab: "lineage", numbers: "ABC-001" },
      "/data",
      { tab: "lineage", numbers: "ABC-001" },
    ],
    ["/settings", { section: "connections" }, "/system", { tab: "network" }],
    ["/settings", { section: "javlibrary_sync" }, "/forum-links", { tab: "javlibrary" }],
    [
      "/feeds/sources",
      { panel: "javlibrary", q: "a" },
      "/forum-links",
      { tab: "javlibrary", q: "a" },
    ],
  ])("%s %o → %s", (path, search, to, expected) => {
    expect(movedTo(path, search)).toEqual({ to, search: expected });
  });

  it.each<[string, Search]>([
    ["/", {}],
    ["/system", {}],
    ["/system", { tab: "logs" }],
    ["/system", { tab: "network" }],
    ["/data", { tab: "lineage" }],
    ["/settings", { section: "sites" }],
    ["/settings", {}],
    ["/feeds/sources", { q: "javlibrary" }],
    ["/logs/today", {}],
    ["/system", { tab: ["data"] }],
  ])("%s %o 不动", (path, search) => {
    expect(movedTo(path, search)).toBeNull();
  });

  it("新位置不会再被转走 (没有链式跳转, 也没有死循环)", () => {
    for (const page of MOVED_PAGES) {
      const target = movedTo(page.from, page.when ?? {});
      expect(target, page.from).not.toBeNull();
      if (target != null) expect(movedTo(target.to, target.search), page.from).toBeNull();
    }
  });
});
