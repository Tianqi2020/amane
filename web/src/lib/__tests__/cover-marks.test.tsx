import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { getConfigQueryKey } from "@/client/@tanstack/react-query.gen";
import type { CoverMarkPosition, CoverMarkStyle } from "@/client/types.gen";
import { type CoverMarkContents, CoverMarks } from "@/components/cover-marks/cover-marks";
import {
  applyToSurface,
  marksAt,
  moveMark,
  resetMark,
  setMark,
  shiftMark,
} from "@/lib/cover-marks/edit";
import {
  COVER_MARKS,
  COVER_SURFACES,
  type CoverMarkDef,
  type CoverMarkKey,
  type CoverSurface,
} from "@/lib/cover-marks/registry";
import { NO_OVERRIDES, resolveMarks } from "@/lib/cover-marks/resolve";
// jsdom 缺的 matchMedia 在这里补.
import "./route-harness";

afterEach(cleanup);

const ids = (marks: readonly { def: { id: string } }[]) => marks.map((mark) => mark.def.id);
const at = (overrides: CoverMarkStyle[], surface: CoverSurface, position: CoverMarkPosition) =>
  ids(marksAt(overrides, surface, position, "dark"));

describe("登记表", () => {
  it.each(COVER_SURFACES)("%s: id 不重复、写法合后端的规则, 颜色都能解析", (surface) => {
    const defs: readonly CoverMarkDef[] = COVER_MARKS[surface];
    expect(new Set(defs.map((def) => def.id)).size).toBe(defs.length);
    for (const def of defs) {
      expect(`${surface}.${def.id}`).toMatch(/^[a-z]+\.[a-z0-9_]+$/);
      for (const token of [
        def.defaults.text_color,
        def.defaults.icon_color,
        def.defaults.background,
      ]) {
        expect(token).toMatch(/^(#[0-9a-f]{6}|auto|[a-z]+\.([0-9]|filled))$/);
      }
    }
    for (const scheme of ["light", "dark"] as const) {
      for (const mark of resolveMarks(surface, NO_OVERRIDES, scheme)) {
        const expectWhite = mark.def.defaults.icon_color === "#ffffff";
        // 色名写错会落到白色.
        if (!expectWhite && mark.def.defaults.icon_color !== "auto") {
          expect(mark.style.icon_color).not.toBe("#ffffff");
        }
      }
    }
  });

  it.each<[string, "light" | "dark", string, string]>([
    // 与 Mantine 徽标的 autoContrast 一致: 黄、青底黑字, 蓝、红底白字.
    ["work.new", "dark", "#f08c00", "#000000"],
    ["work.download_links", "dark", "#099268", "#000000"],
    ["work.download_links", "light", "#12b886", "#000000"],
    ["work.download_pending", "dark", "#1971c2", "#ffffff"],
    ["work.held", "light", "#fab005", "#ffffff"],
  ])("%s 在 %s 主题的底色与字色", (key, scheme, background, text) => {
    const mark = resolveMarks("work", NO_OVERRIDES, scheme).find((item) => item.key === key);
    expect(mark?.style).toMatchObject({ background, text_color: text });
  });
});

describe("改一个标记", () => {
  it.each<[string, Parameters<typeof setMark>[2], CoverMarkStyle[]]>([
    ["改大小", { size: 20 }, [{ id: "movie.score", size: 20 }]],
    ["不显示", { visible: false }, [{ id: "movie.score", visible: false }]],
    ["与默认相同的不存", { size: 12, bold: true, text_color: "#ffffff" }, []],
    ["默认颜色也不存", { icon_color: "#ffd43b" }, []],
  ])("%s", (_name, patch, expected) => {
    expect(setMark([], "movie.score", patch, "dark")).toEqual(expected);
  });

  it("改回默认值后这一条就没了, 别的标记和登记表里没有的不动", () => {
    const other: CoverMarkStyle[] = [
      { id: "movie.vr", size: 14 },
      { id: "movie.gone_later", size: 9 },
    ];
    const changed = setMark(other, "movie.score", { size: 20 }, "dark");
    expect(changed).toHaveLength(3);
    expect(setMark(changed, "movie.score", { size: 12 }, "dark")).toEqual(other);
    expect(resetMark(changed, "movie.score")).toEqual(other);
  });

  it("没改过文字颜色的标记, 换了底色后文字按新底色取黑白", () => {
    const text = (background: string) =>
      resolveMarks("work", setMark([], "work.new", { background }, "dark"), "dark").find(
        (mark) => mark.key === "work.new",
      )?.style.text_color;
    expect(text("#ffffff")).toBe("#000000");
    expect(text("#101010")).toBe("#ffffff");
  });

  it("没有图标的标记只能显示文字", () => {
    const [mark] = resolveMarks("work", [{ id: "work.owned", content: "icon" }], "dark").filter(
      (item) => item.key === "work.owned",
    );
    expect(mark.style.content).toBe("text");
  });

  it("把大小和字体用到一类的全部标记, 不影响别的封面", () => {
    const next = applyToSurface(
      [{ id: "actor.age", visible: false }],
      "actor",
      { size: 16, font: "kai", bold: true },
      "dark",
    );
    expect(next).toHaveLength(COVER_MARKS.actor.length);
    expect(next.every((mark) => mark.size === 16 && mark.font === "kai")).toBe(true);
    expect(next.find((mark) => mark.id === "actor.age")?.visible).toBe(false);
  });
});

describe("位置与先后", () => {
  const top = ["held", "missing", "source_none", "discarded", "vr", "score", "my_score"];

  it("默认先后就是登记的先后", () => {
    expect(at([], "movie", "top_right")).toEqual(top);
  });

  it("移到别处排在最后, 移回来回到原来的位置, 不留记录", () => {
    const moved = moveMark([], "movie.vr", "top_left", "dark");
    expect(at(moved, "movie", "top_left").at(-1)).toBe("vr");
    expect(at(moved, "movie", "top_right")).not.toContain("vr");
    const back = moveMark(moved, "movie.vr", "top_right", "dark");
    expect(back).toEqual([]);
    expect(moveMark([], "movie.vr", "bottom_right_2", "dark")[0]).toMatchObject({
      position: "bottom_right_2",
      order: 10,
    });
  });

  it.each<[string, CoverMarkKey, -1 | 1, string[] | null]>([
    ["往前", "movie.missing", -1, ["missing", "held", ...top.slice(2)]],
    ["往后", "movie.held", 1, ["missing", "held", ...top.slice(2)]],
    [
      "插到中间",
      "movie.vr",
      -1,
      ["held", "missing", "source_none", "vr", "discarded", "score", "my_score"],
    ],
    ["移到最后", "movie.score", 1, [...top.slice(0, 5), "my_score", "score"]],
    ["已在最前", "movie.held", -1, null],
    ["已在最后", "movie.my_score", 1, null],
  ])("%s", (_name, key, step, expected) => {
    const next = shiftMark([], key, step, "dark");
    expect(next && at(next, "movie", "top_right")).toEqual(expected);
  });

  it("来回挪很多次先后仍分得清", () => {
    let marks: CoverMarkStyle[] = [];
    for (let i = 0; i < 40; i++) {
      marks = shiftMark(marks, "movie.vr", i % 2 === 0 ? -1 : 1, "dark") ?? marks;
      marks = shiftMark(marks, "movie.discarded", i % 2 === 0 ? 1 : -1, "dark") ?? marks;
    }
    const orders = marksAt(marks, "movie", "top_right", "dark").map((mark) => mark.order);
    expect(new Set(orders).size).toBe(orders.length);
  });
});

function show<S extends CoverSurface>(
  surface: S,
  marks: CoverMarkContents<S>,
  overrides: CoverMarkStyle[] = [],
) {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(getConfigQueryKey(), { ui: { cover_marks: overrides } });
  return render(
    <QueryClientProvider client={client}>
      <MantineProvider>
        <CoverMarks surface={surface} marks={marks} />
      </MantineProvider>
    </QueryClientProvider>,
  );
}

describe("封面上的标记", () => {
  const chips = () =>
    [...document.querySelectorAll("[data-cover-mark]")].map((el) =>
      el.getAttribute("data-cover-mark"),
    );

  it("只显示卡片给了内容的, 设成不显示的不出", () => {
    const marks = {
      censored: { label: "有码" },
      vr: null,
      held: false,
      score: { label: "8" },
    } as const;
    show("movie", marks);
    expect(chips()).toEqual(["movie.censored", "movie.score"]);
    cleanup();
    show("movie", marks, [{ id: "movie.score", visible: false }]);
    expect(chips()).toEqual(["movie.censored"]);
    cleanup();
    show("movie", marks, [
      { id: "movie.score", visible: false },
      { id: "movie.censored", visible: false },
    ]);
    expect(chips()).toEqual([]);
  });

  it("大小、字体、颜色照设置来", () => {
    show("movie", { score: { label: "8.12" } }, [
      {
        id: "movie.score",
        size: 20,
        font: "mono",
        bold: false,
        text_color: "#112233",
        background: "#445566",
        opacity: 50,
      },
    ]);
    const chip = document.querySelector<HTMLElement>("[data-cover-mark]");
    expect(chip?.style).toMatchObject({
      fontSize: "1.25rem",
      fontWeight: "400",
      color: "rgb(17, 34, 51)",
      background: "rgba(68, 85, 102, 0.5)",
    });
    expect(chip?.style.fontFamily).toContain("monospace");
  });

  it("只显示图标时文字改放在无障碍名称里", () => {
    show("actor", { female: { label: "女" } });
    expect(screen.queryByText("女")).toBeNull();
    expect(screen.getByRole("img", { name: "女" })).toBeTruthy();
    cleanup();
    show("actor", { female: { label: "女" } }, [{ id: "actor.female", content: "text" }]);
    expect(screen.getByText("女")).toBeTruthy();
    expect(document.querySelector("svg")).toBeNull();
  });

  it("能点的标记点得到", () => {
    const onClick = vi.fn();
    show("work", { download_links: { label: "有链接", onClick, testId: "links" } });
    fireEvent.click(screen.getByTestId("links"));
    expect(onClick).toHaveBeenCalledOnce();
  });
});
