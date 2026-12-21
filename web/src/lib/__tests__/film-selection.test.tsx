import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { MetadataListItem } from "@/client/types.gen";
import { useAddFilms, useFilmSelection, usePosterSelection } from "@/hooks/use-film-selection";

function film(id: number): MetadataListItem {
  return { id, number: `ABC-${String(id).padStart(3, "0")}` } as MetadataListItem; // 选择只看 id
}

function setup(scope = "a") {
  const items = [film(1), film(2), film(3)];
  const view = renderHook(
    ({ scopeKey }: { scopeKey: string }) => {
      const selection = useFilmSelection(scopeKey);
      return {
        selection,
        poster: usePosterSelection(selection, items),
        adder: useAddFilms(selection),
      };
    },
    { initialProps: { scopeKey: scope } },
  );
  const picked = () => view.result.current.selection.films.map((item) => item.id);
  return { ...view, items, picked };
}

describe("海报墙多选", () => {
  it("没开选择模式时海报墙拿不到选择; 开了以后按卡片勾选与取消", () => {
    const { result, picked } = setup();
    expect(result.current.poster).toBeUndefined();
    act(() => result.current.selection.toggleMode());
    act(() => result.current.poster?.onToggle(2));
    act(() => result.current.poster?.onToggle(1));
    expect(picked()).toEqual([2, 1]);
    act(() => result.current.poster?.onToggle(2));
    // 不在这一处的编号不会被选上.
    act(() => result.current.poster?.onToggle(99));
    expect(picked()).toEqual([1]);
  });

  it("换筛选条件清空选择但留在选择模式; 退出选择模式也清空", () => {
    const { result, rerender, picked } = setup();
    act(() => result.current.selection.toggleMode());
    act(() => result.current.selection.add([film(1), film(2), film(1)]));
    expect(picked()).toEqual([1, 2]);
    rerender({ scopeKey: "b" });
    expect(picked()).toEqual([]);
    expect(result.current.selection.active).toBe(true);
    act(() => result.current.selection.add([film(3)]));
    act(() => result.current.selection.toggleMode());
    expect(picked()).toEqual([]);
  });

  it.each([
    ["条件没变", "a", [1, 2]],
    ["取回之前换了条件", "b", []],
  ])("现取整个系列再选上: %s", async (_name, nextScope, expected) => {
    const { result, rerender, picked } = setup();
    act(() => result.current.selection.toggleMode());
    let deliver: (films: MetadataListItem[]) => void = () => undefined;
    const pending = new Promise<MetadataListItem[]>((resolve) => {
      deliver = resolve;
    });
    let done: Promise<void> = Promise.resolve();
    act(() => {
      done = result.current.adder.addFilms(() => pending);
    });
    expect(result.current.adder.busy).toBe(true);
    rerender({ scopeKey: nextScope });
    await act(async () => {
      deliver([film(1), film(2)]);
      await done;
    });
    expect(picked()).toEqual(expected);
    expect(result.current.adder.busy).toBe(false);
  });

  it("取整个系列失败时不改选择, 按钮恢复可用", async () => {
    const { result, picked } = setup();
    act(() => result.current.selection.toggleMode());
    act(() => result.current.selection.add([film(3)]));
    await act(async () => {
      await result.current.adder.addFilms(() => Promise.reject(new Error("断网")));
    });
    expect(picked()).toEqual([3]);
    expect(result.current.adder.busy).toBe(false);
  });
});
