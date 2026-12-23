import { describe, expect, it } from "vitest";
import { NAV_GROUPS, SIDEBAR_GROUPS } from "@/components/layout/app-shell";
import {
  arrangeNav,
  navOwner,
  PLACED,
  SIDEBAR,
  TAB_PAGES,
  visibleNav,
} from "@/components/layout/nav-layout";
import { movedTo } from "@/lib/moved-pages";

const sidebarPaths = SIDEBAR.flatMap((group) => group.items.map((item): string => item.to));

describe("侧栏登记表", () => {
  it("每一项都取得到名称与图标, 没有重复", () => {
    const items = SIDEBAR_GROUPS.flatMap((group) => group.items);
    expect(items.map((item) => item.to)).toEqual(sidebarPaths);
    expect(new Set(sidebarPaths).size).toBe(sidebarPaths.length);
  });

  it("上游侧栏里的每个页面都登记了去处, 不会悄悄少一个入口", () => {
    const placed = new Set<string>([...sidebarPaths, ...Object.keys(PLACED)]);
    const missing = NAV_GROUPS.flatMap((group) => group.items)
      .map((item) => item.to)
      .filter((to) => !placed.has(to));
    expect(missing).toEqual([]);
  });

  it("登记为搬走的地址, 跳转表真的把它转到那一页", () => {
    for (const [path, placement] of Object.entries(PLACED)) {
      if ("movedTo" in placement) expect(movedTo(path, {})?.to, path).toBe(placement.movedTo);
      else expect(movedTo(path, {}), path).toBeNull();
    }
  });

  it("有自己名字的页签页与登记的去处一致", () => {
    const placed: Record<string, object> = PLACED;
    for (const page of TAB_PAGES) expect(placed[page.to], page.to).toEqual({ tabOf: page.of });
  });

  it.each<[string, readonly string[], string | null]>([
    ["/", [], "/"],
    ["/meta/12", [], "/meta"],
    ["/series-gaps/3", [], "/meta"],
    ["/saved-queries/1", [], "/"],
    ["/feeds/sources", [], "/feeds"],
    ["/manual", [], null],
    // 助理隐藏时「查询预设」自己占一项.
    ["/saved-queries", ["/"], "/saved-queries"],
  ])("%s (隐藏 %o) 高亮 %s", (pathname, hidden, expected) => {
    const items = visibleNav(SIDEBAR_GROUPS, (to) => !hidden.includes(to)).flatMap(
      (group) => group.items,
    );
    expect(navOwner(pathname, items)).toBe(expected);
  });

  it("助理与查询预设都隐藏时, 两个都不显示", () => {
    const items = visibleNav(SIDEBAR_GROUPS, (to) => to !== "/" && to !== "/saved-queries").flatMap(
      (group) => group.items,
    );
    expect(items.map((item) => item.to)).not.toContain("/");
    expect(items.map((item) => item.to)).not.toContain("/saved-queries");
  });

  it("上游删掉某一项而登记表还在引用时报出是哪一项", () => {
    const without = NAV_GROUPS.map((group) => ({
      ...group,
      items: group.items.filter((item) => item.to !== "/actors"),
    }));
    expect(() => arrangeNav(without)).toThrow("/actors");
  });
});
