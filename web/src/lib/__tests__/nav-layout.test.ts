import { describe, expect, it } from "vitest";
import { NAV_GROUPS, SIDEBAR_GROUPS } from "@/components/layout/app-shell";
import { arrangeNav, PLACED, SIDEBAR } from "@/components/layout/nav-layout";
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

  it("上游删掉某一项而登记表还在引用时报出是哪一项", () => {
    const without = NAV_GROUPS.map((group) => ({
      ...group,
      items: group.items.filter((item) => item.to !== "/actors"),
    }));
    expect(() => arrangeNav(without)).toThrow("/actors");
  });
});
