// (fork) 内容已在库: 页头措辞、弃置对话框的预填、页签叫法、筛选参数往返、落盘前确认的进出清单.
import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeAll, describe, expect, it, vi } from "vitest";
import {
  getConfigQueryKey,
  getMovieCompilationHeadlineQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type {
  ContentOverlapBrief,
  MovieCompilationHeadline,
  OverlapPresence,
  OverlapRelation,
} from "@/client/types.gen";
import {
  compilationFiltersOf,
  compilationSearchOf,
  isCompilationFilterActive,
  NO_COMPILATION_FILTER,
} from "@/components/compilation/compilation-filter";
import { ContentOverlapHeadline } from "@/components/compilation/content-overlap-headline";
import { useDiscardFilm } from "@/components/metadata/discard";
import { DiscardMoves } from "@/components/reviews/discard-moves";
import i18n from "@/i18n";
import { containersTabKey, sourcesTabKey } from "@/lib/compilation-overlap";
import { metaSearchSchema } from "@/lib/media/browse";
import { renderAt } from "./route-harness";

beforeAll(async () => {
  // jsdom 没有 ResizeObserver, 弃置对话框里的控件要用.
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  // jsdom 没有 document.fonts, 弃置对话框里自动撑高的输入框要用.
  Object.defineProperty(document, "fonts", {
    value: { addEventListener: () => {}, removeEventListener: () => {} },
  });
  await i18n.changeLanguage("zh-CN");
});

function client() {
  return new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
}

const render = (queries: QueryClient, ui: ReactNode) =>
  renderAt(
    "/page",
    <QueryClientProvider client={queries}>
      <MantineProvider>{ui}</MantineProvider>
    </QueryClientProvider>,
  );

function item(
  number: string,
  presence: OverlapPresence,
  relation: OverlapRelation,
): ContentOverlapBrief {
  return { movie_id: 2, number, presence, relation, basis: "sound" };
}

function summary(extra: Partial<MovieCompilationHeadline>): MovieCompilationHeadline {
  return {
    kind: null,
    containers_recut: false,
    overlaps: [],
    covering: [],
    coverage: null,
    form: null,
    listening: false,
    ...extra,
  };
}

async function headline(extra: Partial<MovieCompilationHeadline>) {
  const queries = client();
  queries.setQueryData(
    getMovieCompilationHeadlineQueryKey({ path: { metadata_id: 1 } }),
    summary(extra),
  );
  const onDiscard = vi.fn();
  await render(queries, <ContentOverlapHeadline metadataId={1} onDiscard={onDiscard} />);
  return onDiscard;
}

const text = () => document.body.textContent ?? "";
const discardButtons = () => screen.queryAllByRole("button", { name: "弃置…" });

describe("content-overlap-headline", () => {
  it("可弃置候选: 列出全部包含方, 弃置按钮带上原因与番号说明", async () => {
    const onDiscard = await headline({
      overlaps: [
        item("VDD-157", "candidate", "recut_of"),
        item("VDD-158", "candidate", "recut_of"),
        item("ONEZ-001", "possible", "included_in"),
      ],
    });
    expect(text()).toContain("内容已在库: 剪自 VDD-157、VDD-158 · 可弃置候选");
    expect(text()).toContain("可能已在库: 被 ONEZ-001 收录");
    expect(discardButtons()).toHaveLength(1);
    fireEvent.click(discardButtons()[0]);
    expect(onDiscard).toHaveBeenCalledWith({
      reason: "内容已在库",
      comment: "剪自 VDD-157、VDD-158",
    });
  });

  it("内容相同两边都标, 只写一次", async () => {
    const onDiscard = await headline({
      overlaps: [item("DFE-056", "same", "reissue_of")],
      covering: [item("DFE-056", "same", "reissue_of")],
    });
    expect(text().match(/DFE-056/g)).toHaveLength(1);
    expect(text()).toContain("内容相同: 与 DFE-056");
    fireEvent.click(discardButtons()[0]);
    expect(onDiscard).toHaveBeenCalledWith({
      reason: "内容已在库",
      comment: "与 DFE-056 内容相同",
    });
  });

  it("重发对没比过声纹写可能相同, 不给弃置按钮", async () => {
    await headline({
      overlaps: [item("DFE-056", "possible", "reissue_of")],
      covering: [item("DFE-056", "possible", "reissue_of")],
    });
    expect(text()).toContain("可能相同: 与 DFE-056");
    expect(text().match(/DFE-056/g)).toHaveLength(1);
    expect(discardButtons()).toHaveLength(0);
  });

  it("原片一方写被剪成, 不给弃置按钮", async () => {
    await headline({ covering: [item("CLO-292", "candidate", "recut_of")] });
    expect(text()).toContain("被剪成 CLO-292 (内容已在库, 可弃置)");
    expect(discardButtons()).toHaveLength(0);
  });

  it("包含方一侧单独出现的内容相同、重发对按状态写, 不说成可能已在库", async () => {
    await headline({ covering: [item("DFE-056", "same", "reissue_of")] });
    expect(text()).toContain("内容相同: 与 DFE-056");
    expect(text()).not.toContain("可能");
    expect(discardButtons()).toHaveLength(0);
  });

  it("包含方一侧单独出现的重发对写可能相同", async () => {
    await headline({ covering: [item("DFE-056", "possible", "reissue_of")] });
    expect(text()).toContain("可能相同: 与 DFE-056");
    expect(text()).not.toContain("已在库");
  });

  it("弃置的原因与评价是固定中文, 不随界面语言变", async () => {
    await i18n.changeLanguage("en");
    try {
      const onDiscard = await headline({
        overlaps: [item("VDD-157", "candidate", "recut_of")],
      });
      fireEvent.click(screen.getByRole("button", { name: /Discard/ }));
      expect(onDiscard).toHaveBeenCalledWith({ reason: "内容已在库", comment: "剪自 VDD-157" });
    } finally {
      await i18n.changeLanguage("zh-CN");
    }
  });

  it("精选总集编写声纹对上多少, 百分数向下取整; 配信短片加徽标", async () => {
    await headline({
      kind: "selection",
      coverage: {
        sources_total: 5,
        sources_in_library: 3,
        film_seconds: 7200,
        matched_ratio: 0.996,
        unmatched_seconds: 72,
      },
      form: "digital_short",
    });
    expect(text()).toContain("原片在库 3/5, 声纹对上 99%, 没对上 1.2 分钟");
    expect(text()).toContain("配信短片");
  });
});

function DiscardHost() {
  const discard = useDiscardFilm(1);
  return (
    <>
      <button
        type="button"
        onClick={() => discard.openWith({ reason: "内容已在库", comment: "剪自 VDD-157" })}
      >
        open
      </button>
      {discard.modal}
    </>
  );
}

async function openDiscard(presets: string[]) {
  const queries = client();
  queries.setQueryData(getConfigQueryKey(), { discard: { preset_reasons: presets } });
  await render(queries, <DiscardHost />);
  fireEvent.click(screen.getByText("open"));
  return waitFor(() => screen.getByRole("textbox", { name: "评价 (可选)" }) as HTMLTextAreaElement);
}

describe("openWith 预填", () => {
  it("原因是预设时勾上预设, 评价写番号说明", async () => {
    const comment = await openDiscard(["内容已在库", "画质差"]);
    expect(comment.value).toBe("剪自 VDD-157");
    expect((screen.getByRole("checkbox", { name: "内容已在库" }) as HTMLInputElement).checked).toBe(
      true,
    );
  });

  it("不是预设时填进自定义原因; 已写的评价不覆盖", async () => {
    const comment = await openDiscard([]);
    expect(text()).toContain("内容已在库");
    fireEvent.change(comment, { target: { value: "我写的" } });
    fireEvent.click(screen.getByText("open"));
    expect(comment.value).toBe("我写的");
  });
});

describe("页签名", () => {
  it("按本片种类叫收录页签, 收录方全是重新剪辑时叫被剪成", () => {
    expect([sourcesTabKey("recut"), sourcesTabKey("clips"), sourcesTabKey("selection")]).toEqual([
      "sourcesRecut",
      "sourcesClips",
      "sources",
    ]);
    expect(containersTabKey(true)).toBe("containersRecut");
    expect(containersTabKey(false)).toBe("containers");
    expect(i18n.t("metadata:detailTabs.sourcesRecut")).toBe("剪自");
    expect(i18n.t("metadata:detailTabs.containersRecut")).toBe("被剪成");
    expect(i18n.t("metadata:detailTabs.sourcesClips")).toBe("收录的短片");
  });
});

describe("筛选参数往返", () => {
  it("内容是否在库与配信短片写进地址再读回来", () => {
    const filters = {
      ...NO_COMPILATION_FILTER,
      overlap: "candidate" as const,
      form: "digital_short" as const,
    };
    const parsed = metaSearchSchema.parse(compilationSearchOf(filters));
    expect(compilationFiltersOf(parsed)).toEqual(filters);
    expect(isCompilationFilterActive(filters)).toBe(true);
    expect(isCompilationFilterActive(NO_COMPILATION_FILTER)).toBe(false);
    const bad = metaSearchSchema.parse({ compilation_overlap: "same", compilation_form: "long" });
    expect(compilationFiltersOf(bad)).toEqual(NO_COMPILATION_FILTER);
  });
});

describe("落盘前确认的待弃置", () => {
  it("部数按影片算, 找不到原来的媒体库时写明", async () => {
    const film = { metadata_id: 2, number: "XYZ-002", path: "/d/XYZ-002.mp4" };
    await render(
      client(),
      <DiscardMoves
        discard={{
          entering: [
            { ...film, metadata_id: 1, number: "XYZ-001", path: "/a/1.mp4" },
            { ...film, metadata_id: 1, number: "XYZ-001", path: "/a/2.mp4" },
          ],
          leaving: [{ ...film, home: null }],
        }}
      />,
    );
    expect(screen.getByRole("button", { name: "这次整理会移进待弃置: 1 部" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "标记已撤、会移回: 1 部" }));
    expect(text()).toContain("找不到原来的媒体库, 会留在原处");
    expect(text()).toContain("移回的去向按媒体库记录推算, 实际以整理时为准");
  });

  it.each([
    ["failed", [], "待弃置的进出没算出来, 详见日志"],
    ["library_in_use", ["甲", "乙"], "待弃置文件夹被媒体库占用 (甲, 乙), 整理会拒绝"],
    ["mapping_timeout", [], "映射盘没查到, 按字面比较路径, 进出可能不准"],
  ] as const)("没列进出时说明原因: %s", async (problem, libraries, line) => {
    await render(
      client(),
      <DiscardMoves
        discard={{ entering: [], leaving: [], problem, problem_libraries: [...libraries] }}
      />,
    );
    expect(text()).toContain(line);
  });
});
