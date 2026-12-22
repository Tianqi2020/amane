import { MantineProvider } from "@mantine/core";
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, describe, expect, it } from "vitest";

import type { MetadataListItem } from "@/client/types.gen";
import { FilmGroupCheckbox } from "@/components/media/film-selection";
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

describe("系列行的全选", () => {
  afterEach(cleanup);

  it("一行没加载完时每次都重新取整个系列: 再选上的是影片现在的状态", async () => {
    const versions = [null, "2026-01-02T00:00:00Z"];
    const picked: (string | null | undefined)[][] = [];
    function Row() {
      const selection = useFilmSelection("a");
      const { active, toggleMode } = selection;
      useEffect(() => {
        if (!active) toggleMode();
      });
      picked.push(selection.films.map((item) => item.discarded_at));
      return (
        <FilmGroupCheckbox
          selection={selection}
          loaded={[film(1)]}
          all={{
            total: 2,
            fetch: () => {
              const discarded_at = versions.shift();
              return Promise.resolve([film(1), film(2)].map((item) => ({ ...item, discarded_at })));
            },
          }}
          label="选中系列"
        />
      );
    }
    render(
      <MantineProvider>
        <Row />
      </MantineProvider>,
    );
    const click = () => act(async () => void fireEvent.click(screen.getByLabelText("选中系列")));
    await click();
    expect(picked.at(-1)).toEqual([null, null]);
    await click();
    expect(picked.at(-1)).toEqual([]);
    await click();
    expect(picked.at(-1)).toEqual(["2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z"]);
  });
});
