import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render as rtlRender, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { describe, expect, it } from "vitest";
import type { SeriesWorkActorHints, SeriesWorkItem, WorkSource } from "@/client/types.gen";
import { WorkCard } from "@/components/series/series-works-section";
import enSeriesGaps from "@/i18n/locales/en/seriesGaps.json";
import zhSeriesGaps from "@/i18n/locales/zh-CN/seriesGaps.json";
import {
  SeriesWorkCover,
  type SeriesWorkImages,
  viewableImages,
} from "@/components/series/series-work-cover";
import { renderAt } from "./route-harness";

// 封面标记读设置, 要 react-query.
const render = (ui: ReactElement) =>
  rtlRender(ui, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={new QueryClient()}>
        <MantineProvider>{children}</MantineProvider>
      </QueryClientProvider>
    ),
  });

function work(number: string, extra: Partial<SeriesWorkItem> = {}): SeriesWorkItem {
  return {
    id: 1,
    number,
    content_id: null,
    title: `${number} 的标题`,
    release: "2024-05-01",
    cover_url: null,
    metadata_id: null,
    library_cover_url: null,
    image_status: "not_found",
    cover_local: null,
    still_urls: [],
    actors: [],
    status: "missing",
    is_new: false,
    in_source: true,
    limited: false,
    kind: "original",
    kind_source: null,
    kind_of: null,
    kind_reason: null,
    edition_of: null,
    edition_form: null,
    other_editions: [],
    format: "2d",
    sources: ["dmm"],
    ...extra,
  };
}

function renderCard(
  target: SeriesWorkItem,
  all: SeriesWorkItem[],
  hints: SeriesWorkActorHints[] = [],
) {
  return renderAt(
    "/page",
    // 作品卡里的加入下载按钮用到 react-query 的变更
    <QueryClientProvider client={new QueryClient()}>
      <WorkCard
        work={target}
        worksByNumber={new Map(all.map((w) => [w.number, w]))}
        actorHints={new Map(hints.map((h) => [h.number, h]))}
        onScrape={() => {}}
        scraping={false}
        onSetKind={() => {}}
        kindPending={false}
      />
    </QueryClientProvider>,
  );
}

const base = work("TEST-001", {
  other_editions: [
    { number: "TEST-001-B", content_id: null, title: "蓝光版标题", form: "bluray" },
    { number: "TEST-001-X", content_id: null, title: "查不到的版本", form: "dod" },
  ],
});
const blu = work("TEST-001-B", {
  id: 2,
  title: "蓝光版标题",
  kind: "edition",
  edition_form: "bluray",
  limited: true,
  other_editions: [{ number: "TEST-001", content_id: null, title: null, form: "original" }],
});

describe("作品卡: 一览没列出的影片", () => {
  it.each<[string, Partial<SeriesWorkItem>, string | null, number]>([
    ["一览仍列出", {}, null, 1],
    ["来源已无", { in_source: false }, "notInSource", 1],
    ["一览里没有", { id: 0, in_source: false, unlisted: true, sources: [] }, "unlisted", 0],
  ])("%s", async (_name, extra, label, kindMenus) => {
    const target = work("TEST-020", { status: "owned", ...extra });
    await renderCard(target, [target]);
    for (const key of ["notInSource", "unlisted"]) {
      expect(screen.queryAllByText(key)).toHaveLength(key === label ? 1 : 0);
    }
    // 不在清单里的改不了种类; 也不属于 MGStage, 不出来源角标.
    expect(screen.queryAllByLabelText("kindMenu.title")).toHaveLength(kindMenus);
    expect(screen.queryByText("source.mgstage")).toBeNull();
  });
});

it("(Q612) 漏列作品的提示不只说 DMM: 系列还可能有 MGStage 来源", () => {
  for (const text of [zhSeriesGaps.unlisted, enSeriesGaps.unlisted])
    expect(text).not.toContain("DMM");
});

describe("作品卡: 其它版本", () => {
  it("「含其它版本」是独立一行, 不在番号行里", async () => {
    await renderCard(base, [base, blu]);
    const line = screen.getByTestId("other-editions-line");
    const numberRow = screen.getByTestId("work-number-row");
    expect(numberRow.contains(line)).toBe(false);
    expect(line.getAttribute("title")).toBeNull();
    expect(line.textContent).toContain("otherEditions");
  });

  it("悬停出现版本作品的番号和标题; 查不到的退回番号、标题、形态名; 悬浮卡里没有嵌套悬浮", async () => {
    await renderCard(base, [base, blu]);
    fireEvent.mouseEnter(screen.getByTestId("other-editions-line"));
    await waitFor(() => expect(screen.getAllByText("TEST-001-B").length).toBeGreaterThan(0));
    expect(screen.getByText("蓝光版标题")).toBeTruthy();
    expect(screen.getAllByText("TEST-001-X").length).toBeGreaterThan(0);
    expect(screen.getByText("查不到的版本")).toBeTruthy();
    expect(screen.getByText("edition.dod")).toBeTruthy();
    // 只有卡片自己那一行; 版本作品 (自己也有其它版本) 在悬浮窗里不再出现这一行.
    expect(screen.getAllByTestId("other-editions-line")).toHaveLength(1);
    // 只读: 悬浮卡里没有改种类菜单按钮、刮削按钮, 封面不能点.
    expect(screen.getAllByLabelText("kindMenu.title")).toHaveLength(1);
    expect(screen.getAllByText("section.scrape")).toHaveLength(1);
    expect(screen.queryByTestId("other-editions-more")).toBeNull(); // 不超过 5 个: 没有「还有 N 个」
  });

  it("版本超过 5 个时悬浮窗末尾提示还有几个", async () => {
    const many = work("TEST-010", {
      other_editions: Array.from({ length: 7 }, (_, i) => ({
        number: `TEST-010-${i}`,
        content_id: null,
        title: null,
        form: "dod",
      })),
    });
    await renderCard(many, [many]);
    fireEvent.mouseEnter(screen.getByTestId("other-editions-line"));
    await waitFor(() => expect(screen.getByTestId("other-editions-more")).toBeTruthy());
    expect(screen.getByTestId("other-editions-more").textContent).toContain("otherEditionsMore");
    expect(screen.queryByText("TEST-010-5")).toBeNull();
  });

  it("悬浮卡里的种类徽标没有提示框", async () => {
    const kinded = work("TEST-020-B", {
      id: 3,
      kind: "edition",
      kind_reason: "判定理由",
      edition_form: "bluray",
      limited: true,
    });
    const host = work("TEST-020", {
      other_editions: [{ number: "TEST-020-B", content_id: null, title: null, form: "bluray" }],
    });
    await renderCard(host, [host, kinded]);
    fireEvent.mouseEnter(screen.getByTestId("other-editions-line"));
    await waitFor(() => expect(screen.getAllByText("TEST-020-B").length).toBeGreaterThan(0));
    const badge = screen.getByText("kind.edition");
    fireEvent.mouseEnter(badge);
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByText("判定理由")).toBeNull();
  });

  it("没有其它版本时不渲染这一行", async () => {
    await renderCard(work("TEST-002"), []);
    expect(screen.queryByTestId("other-editions-line")).toBeNull();
  });
});

describe("作品卡: 演员库推测的演员", () => {
  const agreed: SeriesWorkActorHints = {
    number: "TEST-030",
    actors: [
      { name: "甲", sites: ["avbase", "sougouwiki"] },
      { name: "乙", sites: ["avbase", "javdb"] },
    ],
    agreed: true,
  };
  const single: SeriesWorkActorHints = {
    number: "TEST-030",
    actors: [{ name: "甲", sites: ["sougouwiki"] }],
    agreed: false,
  };
  it.each([
    { name: "几站一致: 标演员库", actors: [], hint: agreed, text: "actorHints.agreed" },
    { name: "只有一个站: 写明是哪个站", actors: [], hint: single, text: "actorHints.single" },
    { name: "一览给了演员时不显示推测", actors: ["丙"], hint: agreed, text: null },
    { name: "没有推测时不出这一行", actors: [], hint: undefined, text: null },
    {
      name: "别的作品的推测不显示在这张卡上",
      actors: [],
      hint: { ...agreed, number: "TEST-031" },
      text: null,
    },
  ])("$name", async ({ actors, hint, text }) => {
    await renderCard(work("TEST-030", { actors }), [], hint ? [hint] : []);
    expect(screen.queryByTestId("work-actor-hints")?.textContent ?? null).toBe(text);
  });

  it("提示框逐位列出是哪些站列的", async () => {
    await renderCard(work("TEST-030"), [], [agreed]);
    fireEvent.mouseEnter(screen.getByTestId("work-actor-hints"));
    await waitFor(() => expect(screen.getByText("actorHints.agreedHint")).toBeTruthy());
    expect(screen.getAllByText("actorHints.listedBy")).toHaveLength(2);
  });
});

describe("作品卡: 来源网站徽标", () => {
  const cases: Array<{ sources: WorkSource[]; badge: boolean }> = [
    { sources: ["dmm"], badge: false },
    { sources: ["dmm", "mgstage"], badge: false },
    { sources: ["mgstage"], badge: true },
  ];
  it.each(cases)("一览来源 $sources → MGSTAGE 徽标 $badge", async ({ sources, badge }) => {
    const target = work("TEST-002", { sources });
    await renderCard(target, [target]);
    expect(screen.queryByText("source.mgstage") !== null).toBe(badge);
  });
});

function images(number: string, extra: Partial<SeriesWorkImages> = {}): SeriesWorkImages {
  return {
    number,
    cover_url: null,
    image_status: "cached",
    cover_local: `/api/series-catalogs/images/${number}/cover.jpg`,
    still_urls: [],
    ...extra,
  };
}

/** 依次让当前显示的图「加载完成」(按表里的尺寸) 或「加载失败」, 直到不再换图; 返回最后显示的图. */
type ImageSize = readonly [number, number] | "error";

function settle(sizes: Record<string, ImageSize>): HTMLImageElement {
  for (let i = 0; i < 10; i++) {
    const img = screen.getByTestId("series-work-image");
    if (!(img instanceof HTMLImageElement)) throw new Error("not an img");
    if (img.style.opacity === "1") return img;
    const size = sizes[img.getAttribute("src") ?? ""];
    if (size === undefined) throw new Error(`no size for ${img.getAttribute("src")}`);
    if (size === "error") {
      fireEvent.error(img);
    } else {
      Object.defineProperty(img, "naturalWidth", { value: size[0], configurable: true });
      Object.defineProperty(img, "naturalHeight", { value: size[1], configurable: true });
      fireEvent.load(img);
    }
  }
  throw new Error("image never settled");
}

describe("系列作品封面: 竖图换候选", () => {
  const cover = (n: string) => `/api/series-catalogs/images/${n}/cover.jpg`;
  const still = (n: string) => `/api/series-catalogs/images/${n}/still-01.jpg`;
  const cases: Array<{
    name: string;
    work: SeriesWorkImages;
    alternates: SeriesWorkImages[];
    sizes: Record<string, ImageSize>;
    src: string;
    fit: "cover" | "contain";
  }> = [
    {
      name: "横版封面照常显示",
      work: images("A-1", { still_urls: [still("A-1")] }),
      alternates: [],
      sizes: { [cover("A-1")]: [800, 538] },
      src: cover("A-1"),
      fit: "cover",
    },
    {
      name: "竖版封面改用第一张剧照",
      work: images("A-1", { still_urls: [still("A-1")] }),
      alternates: [],
      sizes: {
        [cover("A-1")]: [1524, 2161],
        [still("A-1")]: [800, 450],
      },
      src: still("A-1"),
      fit: "cover",
    },
    {
      name: "片库作品用它自己的剧照",
      work: images("A-1", {
        library_cover_url: "/api/resources/a1.jpg",
        library_still_urls: ["/api/resources/a1-1.jpg"],
      }),
      alternates: [],
      sizes: {
        "/api/resources/a1.jpg": [1524, 2161],
        "/api/resources/a1-1.jpg": [800, 450],
      },
      src: "/api/resources/a1-1.jpg",
      fit: "cover",
    },
    {
      name: "没有剧照时换下一部代表作",
      work: images("A-1"),
      alternates: [images("A-2")],
      sizes: {
        [cover("A-1")]: [600, 900],
        [cover("A-2")]: [800, 538],
      },
      src: cover("A-2"),
      fit: "cover",
    },
    {
      name: "封面加载失败用剧照",
      work: images("A-1", { still_urls: [still("A-1")] }),
      alternates: [],
      sizes: { [cover("A-1")]: "error", [still("A-1")]: [800, 450] },
      src: still("A-1"),
      fit: "cover",
    },
    {
      name: "全是竖图时整张缩进框里显示第一张",
      work: images("A-1", { still_urls: [still("A-1")] }),
      alternates: [],
      sizes: {
        [cover("A-1")]: [600, 900],
        [still("A-1")]: [500, 500],
      },
      src: cover("A-1"),
      fit: "contain",
    },
  ];
  it.each(cases)("$name", ({ work, alternates, sizes, src, fit }) => {
    render(<SeriesWorkCover work={work} alternates={alternates} readOnly />);
    const img = settle(sizes);
    expect(img.getAttribute("src")).toBe(src);
    expect(img.style.objectFit).toBe(fit);
  });

  it("候选全部加载失败时显示番号", () => {
    render(<SeriesWorkCover work={images("A-1")} readOnly />);
    fireEvent.error(screen.getByTestId("series-work-image"));
    expect(screen.queryByTestId("series-work-image")).toBeNull();
    expect(screen.getByText("A-1")).toBeTruthy();
  });
});

describe("作品卡: 下载按钮与角标", () => {
  it("缺的片有「加入下载」按钮, 没有角标", async () => {
    const target = work("TEST-010");
    await renderCard(target, [target]);
    expect(screen.getByTestId("download-button-add")).toBeTruthy();
    expect(screen.queryByTestId("download-badge-pending")).toBeNull();
  });

  it("片库里已有视频的片不出下载按钮", async () => {
    const target = work("TEST-011", { status: "owned" });
    await renderCard(target, [target]);
    expect(screen.queryByTestId("download-button-add")).toBeNull();
    expect(screen.queryByTestId("download-button-cancel")).toBeNull();
  });

  it("弃置的只有资料的片: 只有一个「已弃置」, 按钮是「重新下载」", async () => {
    const target = work("TEST-012", { status: "metadata_only", discarded: true });
    await renderCard(target, [target]);
    // 这里没有载入文案, 显示的是键名
    expect(screen.getAllByText(/discarded/).map((node) => node.textContent)).toEqual(["discarded"]);
    expect(screen.getByTestId("download-button-redownload")).toBeTruthy();
  });

  it("进行中的请求: 待下载角标 + 「取消下载」", async () => {
    const target = work("TEST-013", {
      download: { status: "active", kind: "download", state: "pending", jl_state: "pending_add" },
    });
    await renderCard(target, [target]);
    expect(screen.getByTestId("download-badge-pending")).toBeTruthy();
    expect(screen.getByTestId("download-button-cancel")).toBeTruthy();
  });

  it("版本卡不单独加入: 原片在库时没有按钮", async () => {
    const original = work("TEST-014", { status: "owned" });
    const version = work("TEST-014-B", { id: 2, kind: "edition", edition_of: "TEST-014" });
    await renderCard(version, [original, version]);
    expect(screen.queryByTestId("download-button-add")).toBeNull();
  });
});

describe("(Q542) 查看器首图与卡片一致", () => {
  const images: SeriesWorkImages = {
    number: "TEST-030",
    cover_url: null,
    image_status: "cached",
    cover_local: "/cover.jpg",
    still_urls: ["/still-1.jpg", "/still-2.jpg"],
  };

  it.each<[string, [string, number][], string[]]>([
    ["还没判过", [], ["/cover.jpg", "/still-1.jpg", "/still-2.jpg"]],
    [
      "竖版封面: 卡片显示的横版剧照排最前, 封面还在",
      [
        ["/cover.jpg", 0.7],
        ["/still-1.jpg", 1.5],
      ],
      ["/still-1.jpg", "/cover.jpg", "/still-2.jpg"],
    ],
    ["封面加载失败", [["/cover.jpg", 0]], ["/still-1.jpg", "/still-2.jpg"]],
  ])("%s", (_name, ratios, expected) => {
    expect(viewableImages(images, new Map(ratios))).toEqual(expected);
  });
});
