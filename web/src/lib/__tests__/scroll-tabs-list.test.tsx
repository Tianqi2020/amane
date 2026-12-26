// (fork) 横向滚动的页签: 选中项滚到可见处, 用户自己滑动后不拉回.
import { MantineProvider, Tabs } from "@mantine/core";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
// 借它装 matchMedia 与用例间清理.
import "./route-harness";

const LIST_WIDTH = 100;
const TAB_WIDTH = 60;
const offsets = new WeakMap<Element, number>();

beforeEach(() => {
  // jsdom 不排版: 页签按顺序排开, 列表宽 100.
  Object.defineProperty(HTMLElement.prototype, "scrollLeft", {
    configurable: true,
    get(this: Element) {
      return offsets.get(this) ?? 0;
    },
    set(this: Element, value: number) {
      offsets.set(this, value);
    },
  });
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(function (this: Element) {
    let left = 0;
    let width = LIST_WIDTH;
    const list = this.closest('[role="tablist"]');
    if (this.getAttribute("role") === "tab" && list != null) {
      const index = [...list.querySelectorAll('[role="tab"]')].indexOf(this);
      left = index * TAB_WIDTH - list.scrollLeft;
      width = TAB_WIDTH;
    }
    return { left, width, right: left + width } as DOMRect;
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  delete (HTMLElement.prototype as { scrollLeft?: number }).scrollLeft;
});

const view = (names: string[]) => (
  <MantineProvider>
    <Tabs defaultValue="d">
      <ScrollTabsList>
        {names.map((name) => (
          <Tabs.Tab key={name} value={name}>
            {name}
          </Tabs.Tab>
        ))}
      </ScrollTabsList>
    </Tabs>
  </MantineProvider>
);

describe("ScrollTabsList", () => {
  it("首次打开与换选中项时把选中页签滚到可见处", async () => {
    render(view(["a", "b", "c", "d"]));
    const list = screen.getByRole("tablist");
    await waitFor(() => expect(list.scrollLeft).toBe(140));
    fireEvent.click(screen.getByRole("tab", { name: "a" }));
    await waitFor(() => expect(list.scrollLeft).toBe(0));
  });

  it("用户自己滑过之后, 内容变化不把列表拉回去", async () => {
    const { rerender } = render(view(["a", "b", "c", "d"]));
    const list = screen.getByRole("tablist");
    await waitFor(() => expect(list.scrollLeft).toBe(140));
    fireEvent.wheel(list);
    list.scrollLeft = 0;
    await act(async () => {
      rerender(view(["a", "b", "c", "d", "e"]));
    });
    expect(list.scrollLeft).toBe(0);
  });
});
