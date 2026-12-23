import { describe, expect, it } from "vitest";
import { SIDEBAR_GROUPS } from "@/components/layout/app-shell";
import { searchablePages, searchPages } from "@/components/layout/page-search";
import en from "@/i18n/locales/en/common.json";
import common from "@/i18n/locales/zh-CN/common.json";

const pages = searchablePages(SIDEBAR_GROUPS, () => true);
const names: Record<string, unknown> = common.nav;
const aliases: Record<string, string> = common.nav.aliases;
const find = (term: string) =>
  searchPages(pages, term, (page) => ({
    label: String(names[page.labelKey.replace("nav.", "")]),
    aliases: aliases[page.id] ?? "",
  })).map((page) => page.id);

describe("顶栏搜索的页面", () => {
  it("每个页面都有名称与别名, 没有多出来的", () => {
    const ids = pages.map((page) => page.id).sort();
    expect(Object.keys(common.nav.aliases).sort()).toEqual(ids);
    expect(Object.keys(en.nav.aliases).sort()).toEqual(ids);
    expect(new Set(ids).size).toBe(ids.length);
    for (const page of pages) {
      expect(names[page.labelKey.replace("nav.", "")]).toBeTypeOf("string");
    }
  });

  it.each([
    ["日志", ["logs", "data"]],
    ["系列补全", ["series-gaps"]],
    ["女优", ["actors"]],
    ["ＣＲＯＮ", ["schedules"]],
    ["原版核实", ["cloud115"]],
    ["", []],
    ["   ", []],
    ["没有这一页", []],
  ])("搜「%s」", (term, expected) => {
    expect(find(term)).toEqual(expected);
  });

  it("设置里隐藏的功能不列", () => {
    const shown = searchablePages(SIDEBAR_GROUPS, (to) => to !== "/" && to !== "/manual").map(
      (page) => page.id,
    );
    expect(shown).not.toContain("assistant");
    expect(shown).not.toContain("manual");
    expect(shown).toContain("saved-queries");
  });
});
