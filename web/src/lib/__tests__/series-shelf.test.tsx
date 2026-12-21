// (fork) 片库「系列」页签: 循环翻页的取窗、发行时间一栏, 以及系列行的箭头区与两端悬停.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MetadataListItem } from "@/client/types.gen";
import { actorListQueryFromSearch, actorsBrowseSearchSchema } from "@/lib/actors/browse";
import { clearMetadataBrowseFilters, metaSearchSchema } from "@/lib/media/browse";
import { type ShelfEdgeHover, ShelfCarousel } from "@/components/library-shelf/shelf-carousel";
import {
  SHELF_FLIP_INTERVAL_MS,
  shelfReleaseRange,
  shelfWindow,
  stepShelfOffset,
} from "@/lib/series-shelf";
import { renderAt } from "./route-harness";

describe("stepShelfOffset: 循环翻页的起点", () => {
  it.each([
    [0, 10, 1, 1],
    [9, 10, 1, 0],
    [0, 10, -1, 9],
    [3, 10, -14, 9],
    [5, 10, 25, 0],
    [0, 0, 1, 0],
    [4, 0, -1, 0],
  ])("起点 %i, 共 %i 部, 翻 %i → %i", (offset, total, delta, expected) => {
    expect(stepShelfOffset(offset, total, delta)).toBe(expected);
  });
});

describe("shelfWindow: 一行显示哪些", () => {
  const items = ["a", "b", "c", "d", "e"];
  it.each([
    [items, 0, 3, ["a", "b", "c"]],
    [items, 3, 3, ["d", "e", "a"]],
    [items, -1, 3, ["e", "a", "b"]],
    [items, 7, 3, ["c", "d", "e"]],
    [["a", "b"], 1, 3, ["a", "b"]],
    [items, 2, 5, items],
    [[], 3, 4, []],
  ])("%j 从 %i 起每行 %i 部 → %j", (list, offset, perRow, expected) => {
    expect(shelfWindow(list, offset, perRow)).toEqual(expected);
  });
});

describe("shelfReleaseRange: 发行时间一栏", () => {
  it.each([
    ["2021-10-01", "2025-12-24", "2021-10 ～ 2025-12"],
    ["2024-07-01", "2024-07-30", "2024-07"],
    [null, "2025-01-01", "2025-01"],
    ["2020-01-01", null, "2020-01"],
    [null, null, null],
    ["", "", null],
  ])("%s ～ %s → %s", (first, last, expected) => {
    expect(shelfReleaseRange(first, last)).toBe(expected);
  });
});

const film = (n: number): MetadataListItem => ({
  id: n,
  number: `SHF-${String(n).padStart(3, "0")}`,
  content_type: "censored",
});

async function renderRow(count: number, perRow: number, edge: ShelfEdgeHover) {
  await renderAt(
    "/page",
    <QueryClientProvider client={new QueryClient()}>
      <ShelfCarousel
        items={Array.from({ length: count }, (_, i) => film(i + 1))}
        perRow={perRow}
        edge={edge}
      />
    </QueryClientProvider>,
  );
}

/** 当前一行里的番号, 从左到右. */
function shownNumbers(): string[] {
  return [...document.querySelectorAll("[data-slot]")].map(
    (slot) => slot.querySelector("a")?.textContent?.match(/SHF-\d{3}/)?.[0] ?? "",
  );
}

function mouseEnter(element: Element) {
  fireEvent.pointerEnter(element, { pointerType: "mouse" });
}

const OFF: ShelfEdgeHover = { enabled: false, seconds: 3 };
const ON: ShelfEdgeHover = { enabled: true, seconds: 3 };

describe("ShelfCarousel: 系列行左右翻", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("放得下时有几部放几部, 箭头区只隐藏不拿掉", async () => {
    await renderRow(2, 4, ON);
    expect(shownNumbers()).toEqual(["SHF-001", "SHF-002"]);
    const prev = screen.getByLabelText("libraryShelf.prev");
    expect(prev.style.visibility).toBe("hidden");
    mouseEnter(prev);
    mouseEnter(document.querySelector("[data-slot='0']")!);
    act(() => void vi.advanceTimersByTime(5000));
    expect(shownNumbers()).toEqual(["SHF-001", "SHF-002"]);
  });

  it("鼠标移到箭头区立即翻并持续翻, 离开就停; 循环", async () => {
    await renderRow(5, 3, OFF);
    const next = screen.getByLabelText("libraryShelf.next");
    mouseEnter(next);
    expect(shownNumbers()).toEqual(["SHF-002", "SHF-003", "SHF-004"]);
    act(() => void vi.advanceTimersByTime(SHELF_FLIP_INTERVAL_MS * 2));
    expect(shownNumbers()).toEqual(["SHF-004", "SHF-005", "SHF-001"]);
    fireEvent.pointerLeave(next, { pointerType: "mouse" });
    act(() => void vi.advanceTimersByTime(SHELF_FLIP_INTERVAL_MS * 3));
    expect(shownNumbers()).toEqual(["SHF-004", "SHF-005", "SHF-001"]);

    const prev = screen.getByLabelText("libraryShelf.prev");
    mouseEnter(prev);
    fireEvent.pointerLeave(prev, { pointerType: "mouse" });
    expect(shownNumbers()).toEqual(["SHF-003", "SHF-004", "SHF-005"]);
  });

  it("点箭头翻一部; 触屏点按不算悬停", async () => {
    await renderRow(5, 3, OFF);
    const prev = screen.getByLabelText("libraryShelf.prev");
    fireEvent.pointerEnter(prev, { pointerType: "touch" });
    fireEvent.click(prev);
    expect(shownNumbers()).toEqual(["SHF-005", "SHF-001", "SHF-002"]);
  });

  it("两端悬停的设置关着时不翻", async () => {
    await renderRow(5, 3, OFF);
    mouseEnter(document.querySelector("[data-slot='2']")!);
    act(() => void vi.advanceTimersByTime(10_000));
    expect(shownNumbers()).toEqual(["SHF-001", "SHF-002", "SHF-003"]);
  });

  it("开着时停在最右那部上等够秒数才往后翻, 显示倒计时", async () => {
    await renderRow(5, 3, ON);
    mouseEnter(document.querySelector("[data-slot='2']")!);
    expect(screen.getByText("libraryShelf.flipNextIn")).toBeTruthy();
    act(() => void vi.advanceTimersByTime(2900));
    expect(shownNumbers()).toEqual(["SHF-001", "SHF-002", "SHF-003"]);
    act(() => void vi.advanceTimersByTime(200));
    expect(shownNumbers()).toEqual(["SHF-002", "SHF-003", "SHF-004"]);
    expect(screen.queryByText("libraryShelf.flipNextIn")).toBeNull();
  });

  it("没等够就离开, 不翻; 中间的影片不触发", async () => {
    await renderRow(5, 3, ON);
    const first = document.querySelector("[data-slot='0']")!;
    mouseEnter(first);
    expect(screen.getByText("libraryShelf.flipPrevIn")).toBeTruthy();
    act(() => void vi.advanceTimersByTime(1000));
    fireEvent.pointerLeave(first, { pointerType: "mouse" });
    mouseEnter(document.querySelector("[data-slot='1']")!);
    act(() => void vi.advanceTimersByTime(10_000));
    expect(shownNumbers()).toEqual(["SHF-001", "SHF-002", "SHF-003"]);
    expect(screen.queryByText("libraryShelf.flipPrevIn")).toBeNull();
  });
});

describe("收藏按钮与页签的地址参数", () => {
  it.each([
    [{ favorite: true }, true],
    [{ favorite: "true" }, true],
    [{ favorite: false }, undefined],
    [{ favorite: "yes" }, undefined],
    [{}, undefined],
  ])("片库 %j → favorite=%s", (raw, expected) => {
    expect(metaSearchSchema.parse(raw).favorite).toBe(expected);
  });

  it.each([
    [{ tab: "series" }, "series"],
    [{ tab: "actors" }, undefined],
    [{ series_sort: "count", series_order: "asc" }, undefined],
  ])("片库 %j → tab=%s", (raw, expected) => {
    expect(metaSearchSchema.parse(raw).tab).toBe(expected);
  });

  it("清除筛选保留收藏按钮、页签与系列排序, 清掉筛选条件", () => {
    const search = metaSearchSchema.parse({
      favorite: true,
      tab: "series",
      series_sort: "name",
      series_order: "asc",
      q: "旅",
      tag_id: ["3"],
    });
    const cleared = clearMetadataBrowseFilters(search);
    expect(cleared).toMatchObject({
      favorite: true,
      tab: "series",
      series_sort: "name",
      series_order: "asc",
      page: 1,
    });
    expect(cleared.q).toBeUndefined();
    expect(cleared.tag_id).toBeUndefined();
  });

  it.each([
    [{ favorite: true }, true],
    [{ favorite: "1" }, undefined],
    [{}, undefined],
  ])("演员页 %j → 请求参数 favorite=%s", (raw, expected) => {
    expect(actorListQueryFromSearch(actorsBrowseSearchSchema.parse(raw)).favorite).toBe(expected);
  });
});
