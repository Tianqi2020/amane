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
  setRow,
  shiftMark,
  slotsAround,
} from "@/lib/cover-marks/edit";
import { fitMarks, MIN_FONT_PX } from "@/lib/cover-marks/fit";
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
  const top = ["rating", "completeness", "discarded", "vr"];
  const column = (overrides: CoverMarkStyle[]) =>
    slotsAround(overrides, "movie.vr", "dark").slots.map((slot) => slot.id);

  it("默认一个角从外到里: 先本位置, 再靠里的位置; 互斥的共用一行", () => {
    expect(column([])).toEqual(top);
    expect(at([], "movie", "top_right")).toEqual(["score", "my_score"]);
    expect(at([], "movie", "top_right_2")).toEqual(["missing", "source_none", "discarded", "vr"]);
  });

  it("移到别处排在最后, 移回来回到原来的位置, 不留记录", () => {
    const moved = moveMark([], "movie.subtitle", "top_left", "dark");
    expect(at(moved, "movie", "top_left").at(-1)).toBe("subtitle");
    expect(moveMark(moved, "movie.subtitle", "bottom_left_2", "dark")).toEqual([]);
    expect(moveMark([], "movie.vr", "bottom_left_2", "dark")[0]).toMatchObject({
      position: "bottom_left_2",
      order: 150,
    });
  });

  it.each<[string, CoverMarkKey, -1 | 1, string[] | null]>([
    ["往前", "movie.vr", -1, ["rating", "completeness", "vr", "discarded"]],
    ["往后", "movie.discarded", 1, ["rating", "completeness", "vr", "discarded"]],
    ["跨到外侧一组", "movie.missing", -1, ["completeness", "rating", "discarded", "vr"]],
    ["跨到靠里一组", "movie.my_score", 1, ["completeness", "rating", "discarded", "vr"]],
    ["已在最前", "movie.score", -1, null],
    ["已在最后", "movie.vr", 1, null],
  ])("%s", (_name, key, step, expected) => {
    const next = shiftMark([], key, step, "dark");
    expect(next && column(next)).toEqual(expected);
  });

  it("来回挪很多次先后仍分得清", () => {
    let marks: CoverMarkStyle[] = [];
    for (let i = 0; i < 40; i++) {
      marks = shiftMark(marks, "movie.vr", i % 2 === 0 ? -1 : 1, "dark") ?? marks;
      marks = shiftMark(marks, "movie.discarded", i % 2 === 0 ? 1 : -1, "dark") ?? marks;
    }
    expect([...column(marks)].sort()).toEqual([...top].sort());
    const orders = slotsAround(marks, "movie.vr", "dark").slots.map(
      (slot) => `${slot.position}/${slot.marks[0].order}`,
    );
    expect(new Set(orders).size).toBe(orders.length);
  });
});

describe("旧设置", () => {
  const positionOf = (overrides: CoverMarkStyle[], key: CoverMarkKey) =>
    resolveMarks(key.startsWith("movie") ? "movie" : "work", overrides, "dark").find(
      (mark) => mark.key === key,
    )?.style.position;

  it.each<[CoverMarkKey, string, string]>([
    ["movie.vr", "top_right", "top_right_2"],
    ["movie.compilation", "top_left_2", "bottom_right_2"],
    ["work.edition", "top_left", "top_right"],
  ])("%s: 只记了先后的按以前的角放, 只改过样子的用新默认", (id, legacy, current) => {
    expect(positionOf([{ id, order: 5 }], id)).toBe(legacy);
    expect(positionOf([{ id, size: 14 }], id)).toBe(current);
    expect(positionOf([{ id, position: "bottom_left", order: 5 }], id)).toBe("bottom_left");
  });

  it("旧记录再改样子时把位置写明; 挪回默认位置后整条还原", () => {
    const next = setMark([{ id: "movie.vr", order: 5 }], "movie.vr", { size: 14 }, "dark");
    expect(next).toEqual([{ id: "movie.vr", order: 5, size: 14, position: "top_right" }]);
    expect(moveMark([{ id: "movie.vr", order: 5 }], "movie.vr", "top_right_2", "dark")).toEqual([]);
  });

  it("改过先后、位置正好是默认的也写明位置, 不会被当成旧记录", () => {
    const next = shiftMark([], "movie.vr", -1, "dark") ?? [];
    expect(next).toEqual([{ id: "movie.vr", order: 80, position: "top_right_2" }]);
  });
});

function show<S extends CoverSurface>(
  surface: S,
  marks: CoverMarkContents<S>,
  overrides: CoverMarkStyle[] = [],
  topInset = 0,
) {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(getConfigQueryKey(), { ui: { cover_marks: overrides } });
  return render(
    <QueryClientProvider client={client}>
      <MantineProvider>
        <CoverMarks surface={surface} marks={marks} topInset={topInset} />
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
      leaked: false,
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

describe("固定的行", () => {
  const slots = () =>
    [...document.querySelectorAll<HTMLElement>("[data-cover-slot]")].map(
      (el) => `${el.dataset.coverSlot}:${el.style.height}`,
    );
  const rowOf = (key: string) => {
    const mark = document.querySelector(`[data-cover-mark="${key}"]`);
    const slot = mark?.closest("[data-cover-slot]");
    const row = slot?.parentElement;
    const band = row?.parentElement;
    if (!slot || !row || !band) return null;
    return `${[...band.children].indexOf(row)}/${[...row.children].indexOf(slot)}`;
  };

  it("缺别的标记时, 行数、行高和所在行都不变", () => {
    show("movie", {
      censored: { label: "有码" },
      uncensored: { label: "无码" },
      score: { label: "8" },
      discarded: { label: "弃置" },
      vr: { label: "VR" },
      release: { label: "2024-01" },
      compilation: { label: "合集" },
    });
    const full = slots();
    const keys = ["movie.uncensored", "movie.vr", "movie.compilation"];
    const places = keys.map(rowOf);
    cleanup();
    show("movie", {
      uncensored: { label: "无码" },
      vr: { label: "VR" },
      compilation: { label: "合集" },
    });
    expect(slots()).toEqual(full);
    expect(keys.map(rowOf)).toEqual(places);
  });

  it.each([
    ["movie.censored", "movie.uncensored"],
    ["movie.cracked", "movie.leaked"],
  ] as const)("%s 与 %s 共用一行", (first, second) => {
    const one = (key: string) => show("movie", { [key.slice("movie.".length)]: { label: key } });
    one(first);
    const row = rowOf(first);
    cleanup();
    one(second);
    expect(rowOf(second)).toBe(row);
  });

  it("互斥的几个落在同一行; 不显示的不占行, 改了字号行高跟着变", () => {
    show("movie", { my_score: { label: "9" } });
    const mine = rowOf("movie.my_score");
    cleanup();
    show("movie", { score: { label: "8" } });
    expect(rowOf("movie.score")).toBe(mine);
    cleanup();
    show("movie", { vr: { label: "VR" } }, [
      { id: "movie.discarded", visible: false },
      { id: "movie.vr", size: 20 },
    ]);
    expect(slots()).not.toContainEqual(expect.stringMatching(/^discarded:/));
    expect(slots()).toContain("vr:1.875rem");
  });
});

describe("改共用的行", () => {
  const corner = (overrides: CoverMarkStyle[], key: CoverMarkKey = "movie.vr") =>
    slotsAround(overrides, key, "dark").slots.map((slot) => ids(slot.marks).join("+"));

  it("默认共用的行能拆开, 拆出来的紧挨在里面, 别的行不动; 并回去行名就不记了", () => {
    const split = setRow([], "movie.censored", null, "dark") ?? [];
    expect(corner(split, "movie.censored")).toEqual(["uncensored", "censored", "cracked+leaked"]);
    const back = setRow(split, "movie.censored", "movie.uncensored", "dark") ?? [];
    expect(corner(back, "movie.censored")).toEqual(["censored+uncensored", "cracked+leaked"]);
    expect(back).toEqual([]);
  });

  it.each<[CoverSurface, CoverMarkKey, CoverMarkKey]>([
    ["movie", "movie.censored", "movie.uncensored"],
    ["movie", "movie.uncensored", "movie.censored"],
    ["movie", "movie.score", "movie.my_score"],
    ["movie", "movie.missing", "movie.source_none"],
    ["actor", "actor.female", "actor.male"],
    ["work", "work.discarded", "work.owned"],
  ])("%s: %s 拆出来再并回默认, 什么都不记", (_surface, key, partner) => {
    const split = setRow([], key, null, "dark") ?? [];
    expect(setRow(split, key, partner, "dark")).toEqual([]);
  });

  it("整行挪过位置后拆开再并回: 行留在挪到的地方, 左右先后照默认", () => {
    const moved = shiftMark([], "movie.censored", 1, "dark") ?? [];
    const split = setRow(moved, "movie.censored", null, "dark") ?? [];
    const back = setRow(split, "movie.censored", "movie.uncensored", "dark") ?? [];
    expect(corner(back, "movie.censored")).toEqual(["cracked+leaked", "censored+uncensored"]);
  });

  it("并到别的行: 排在右边, 换到那一行的位置", () => {
    const next = setRow([], "movie.vr", "movie.score", "dark") ?? [];
    expect(corner(next)).toEqual(["score+my_score+vr", "missing+source_none", "discarded"]);
    expect(next).toEqual([
      { id: "movie.vr", slot: "rating", position: "top_right", order: 120.001 },
    ]);
    const alone = setRow(next, "movie.vr", null, "dark") ?? [];
    expect(corner(alone)).toEqual(["score+my_score", "vr", "missing+source_none", "discarded"]);
  });

  it("行名和自己同名的标记并过别人之后, 再拆也分得开", () => {
    const joined = setRow([], "movie.cracked", "movie.censored", "dark") ?? [];
    expect(corner(joined, "movie.cracked")).toEqual(["censored+uncensored+cracked", "leaked"]);
    const split = setRow([], "movie.censored", null, "dark") ?? [];
    const onto = setRow(split, "movie.cracked", "movie.censored", "dark") ?? [];
    expect(corner(onto, "movie.censored")).toEqual(["uncensored", "censored+cracked", "leaked"]);
    const apart = setRow(onto, "movie.censored", null, "dark") ?? [];
    expect(corner(apart, "movie.censored")).toEqual([
      "uncensored",
      "cracked",
      "censored",
      "leaked",
    ]);
  });

  it("没有可改的返回 null", () => {
    expect(setRow([], "movie.vr", null, "dark")).toBeNull();
    expect(setRow([], "movie.censored", "movie.uncensored", "dark")).toBeNull();
    expect(setRow([], "movie.censored", "movie.vr", "dark")).toBeNull();
  });

  it.each<[CoverSurface, CoverMarkKey, CoverMarkKey]>([
    ["actor", "actor.male", "actor.female"],
    ["work", "work.owned", "work.discarded"],
    ["work", "work.download_links", "work.download_pending"],
  ])("%s: %s 能从默认的行里拆出来", (surface, key, partner) => {
    const split = setRow([], key, null, "dark") ?? [];
    const rowOf = (id: CoverMarkKey) =>
      resolveMarks(surface, split, "dark").find((mark) => mark.key === id)?.slot;
    expect(rowOf(key)).not.toBe(rowOf(partner));
  });

  it("分类封面的两个标记不在同一个角, 没有可并的", () => {
    expect(slotsAround([], "facet.favorite", "dark").slots).toHaveLength(1);
    expect(slotsAround([], "facet.films", "dark").slots).toHaveLength(1);
  });

  it("旧设置没有行名, 照默认共用; 改过的位置和先后不动", () => {
    const old: CoverMarkStyle[] = [{ id: "movie.censored", position: "bottom_left", order: 5 }];
    const marks = resolveMarks("movie", old, "dark");
    expect(marks.find((mark) => mark.key === "movie.censored")).toMatchObject({
      slot: "mosaic",
      order: 5,
      style: { position: "bottom_left" },
    });
    expect(marks.find((mark) => mark.key === "movie.uncensored")?.slot).toBe("mosaic");
  });

  it("卡片上: 并到一行的同时出现时并排, 拆开后没内容的行照样占着", () => {
    const rows = () =>
      [...document.querySelectorAll("[data-cover-slot]")].map((slot) =>
        [...slot.querySelectorAll("[data-cover-mark]")].map((el) =>
          el.getAttribute("data-cover-mark"),
        ),
      );
    const joined = setRow([], "movie.vr", "movie.score", "dark") ?? [];
    show("movie", { score: { label: "8" }, vr: { label: "VR" } }, joined);
    expect(rows()).toContainEqual(["movie.score", "movie.vr"]);
    cleanup();
    const split = setRow([], "movie.censored", null, "dark") ?? [];
    show("movie", { censored: { label: "有码" } }, split);
    const full = rows().length;
    cleanup();
    show("movie", { censored: { label: "有码" }, uncensored: { label: "无码" } }, split);
    expect(rows()).toHaveLength(full);
    expect(rows()).toContainEqual(["movie.uncensored"]);
  });
});

describe("矮封面上缩小", () => {
  // 默认的影片标记: 右上 4 行、右下 3 行, 行高 18px; 不缩小时两条带共要 150px.
  const top = { left: 2, right: 4, heights: [18, 18, 18, 18] };
  const bottom = { left: 3, right: 3, heights: [18, 18, 18] };
  const fit = (height: number, inset = 0) => fitMarks({ height, inset, minFont: 12, top, bottom });
  const min = MIN_FONT_PX / 12;

  it.each([
    ["还没量到高度", 0, 0, 1],
    ["够高", 162, 0, 1],
    ["矮一些: 按比例缩", 132, 0, 120 / 150],
    ["选择模式让出的 26px 也算进去", 162, 26, 124 / 150],
    ["手机两列的横版卡: 缩完仍全排得下", 109, 0, 97 / 150],
  ])("%s", (_name, height, inset, scale) => {
    expect(fit(height, inset)).toEqual({ scale, gap: 4, top: 4, bottom: 3 });
  });

  it("缩到最小还差一点时先收窄行距, 一行不少", () => {
    // 行高合计 126px, 6 处行距各 1px.
    expect(fit(100)).toEqual({ scale: 88 / 132, gap: 1, top: 4, bottom: 3 });
  });

  it("收窄行距也放不下时字号停在下限, 从最靠里的行去掉", () => {
    const result = fit(109, 26);
    expect(result).toEqual({ scale: min, gap: 1, top: 3, bottom: 3 });
    // 剩下的确实放得下: 上下各三行 56px, 中间 1px.
    expect(113 * result.scale).toBeLessThanOrEqual(109 - 12 - 26);
  });

  it("只有同一列的会相撞: 左右各占一头时不用缩", () => {
    const result = fitMarks({
      height: 100,
      inset: 0,
      minFont: 12,
      top: { left: 4, right: 0, heights: [18, 18, 18, 18] },
      bottom: { left: 0, right: 3, heights: [18, 18, 18] },
    });
    expect(result.scale).toBe(1);
  });

  it("用户把字号设得比下限还小时不缩字", () => {
    const small = fitMarks({ height: 40, inset: 0, minFont: 7, top, bottom });
    expect(small.scale).toBe(1);
    expect(small.top + small.bottom).toBeLessThan(7);
  });
});

describe("缩小接到页面上", () => {
  afterEach(() => vi.restoreAllMocks());

  it("按量到的封面高度缩两条带; 选择模式让出的高度不跟着缩", () => {
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(132);
    const scaleOf = (topInset: number) => {
      show("movie", { censored: { label: "有码" } }, [], topInset);
      const frame = document.querySelector<HTMLElement>("[data-cover-scale]");
      const [top, bottom] = [...(frame?.children ?? [])] as HTMLElement[];
      const scale = Number(frame?.dataset.coverScale);
      // jsdom 把缩放值保留到六位小数.
      for (const band of [top, bottom]) {
        expect(Number(/^scale\((.+)\)$/.exec(band.style.transform)?.[1])).toBeCloseTo(scale, 5);
      }
      expect(top.style.marginTop).toBe(topInset ? `${topInset}px` : "");
      cleanup();
      return scale;
    };
    const plain = scaleOf(0);
    expect(plain).toBeGreaterThan(0);
    expect(plain).toBeLessThan(1);
    expect(scaleOf(26)).toBeLessThan(plain);
  });
});
