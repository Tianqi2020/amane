// (fork) Q448: 审核页的重复块只在一处实现, 别处引用.
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

const sources = import.meta.glob<string>(
  ["../../components/reviews/*.{ts,tsx}", "../../routes/nfo-reviews.tsx"],
  { query: "?raw", import: "default", eager: true },
);
const hooks = import.meta.glob<{ usePageSelection: (ids: number[]) => PageSelection }>(
  "../../components/reviews/use-page-selection.ts",
  { eager: true },
);

interface PageSelection {
  selected: Set<number>;
  allOnPage: boolean;
  toggle: (id: number, on: boolean) => void;
  togglePage: (on: boolean) => void;
}

const holders = (pattern: RegExp) =>
  Object.entries(sources)
    .filter(([, text]) => pattern.test(text))
    .map(([path]) => path.split("/").at(-1));

afterEach(cleanup);

describe("审核页共用块 (Q448)", () => {
  it("番号加标题的单元格只有一份", () => {
    expect(holders(/lineClamp=\{2\}>\s*\{item\.title\}/)).toEqual([]);
  });

  it("「已排整理 / 需手动整理」提示只有一份", () => {
    expect(holders(/t\("organizeQueued"|organizeQueued", \{/)).toEqual(["organize-notice.ts"]);
  });

  it("本页多选只有一份", () => {
    expect(holders(/togglePage[:(] ?\(?on: boolean/)).toEqual(["use-page-selection.ts"]);
  });

  it("表头复选框只作用于本页, 不动别页已选的条目", () => {
    const use = Object.values(hooks)[0]?.usePageSelection;
    expect(use).toBeDefined();
    if (!use) return;
    const { result, rerender } = renderHook(({ ids }) => use(ids), {
      initialProps: { ids: [1, 2] },
    });
    act(() => result.current.togglePage(true));
    expect(result.current.allOnPage).toBe(true);
    rerender({ ids: [3] });
    expect(result.current.allOnPage).toBe(false);
    act(() => result.current.toggle(3, true));
    act(() => result.current.togglePage(false));
    expect([...result.current.selected]).toEqual([1, 2]);
  });
});
