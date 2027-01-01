// (fork) 归组里的影片: 能列全、能收起; 打码处的待审与已判过分两块; 勾选格旁有番号、来源与片名.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { UnmaskGroup, UnmaskRecordItem, UnmaskSpan } from "@/client/types.gen";
import { OrganizeGates } from "@/components/reviews/organize-gates";
import { ExpandableFilms } from "@/components/reviews/expandable-films";
import { UnmaskScores } from "@/components/reviews/unmask-group-films";
import { SpanRow, UnmaskGroupRow } from "@/components/reviews/unmask-reviews";
import i18n from "@/i18n";
import { renderAt } from "./route-harness";

const show = (node: React.ReactNode) =>
  renderAt("/page", <QueryClientProvider client={new QueryClient()}>{node}</QueryClientProvider>);

beforeEach(async () => {
  // jsdom 没有 ResizeObserver, 分段控件要用.
  window.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  await i18n.changeLanguage("zh-CN");
  document.body.innerHTML = "";
});

const film = (id: number) => ({ metadata_id: id, number: `ABC-${String(id).padStart(3, "0")}` });

describe("展开列全", () => {
  it("先列前几部, 点开列全, 再点收起; 按部数写", async () => {
    // 1 号片分两条
    const films = [film(1), ...Array.from({ length: 62 }, (_, i) => film(i + 1))];
    await show(
      <ExpandableFilms
        films={films}
        limit={12}
        render={(f) => <i key={`${f.metadata_id}:${films.indexOf(f)}`}>{f.number}</i>}
      />,
    );
    expect(screen.getAllByText(/^ABC-/)).toHaveLength(12);
    fireEvent.click(screen.getByRole("button", { name: "展开全部 62 部" }));
    expect(screen.getAllByText(/^ABC-/)).toHaveLength(63);
    fireEvent.click(screen.getByRole("button", { name: "收起" }));
    expect(screen.getAllByText(/^ABC-/)).toHaveLength(12);
  });

  it("不超过上限时没有按钮", async () => {
    await show(
      <ExpandableFilms films={[film(1)]} limit={1} render={(f) => <i key={1}>{f.number}</i>} />,
    );
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("不挡整理的写法待审: 番号能列全", async () => {
    const numbers = Array.from({ length: 25 }, (_, i) => film(i + 1).number);
    await show(
      <OrganizeGates
        summary={{
          blocked_films: 0,
          ready_films: 0,
          by_kind: {},
          gate_kinds: [],
          nonblocking: { reviews: 1, by_kind: {}, films: 25, film_numbers: numbers },
        }}
      />,
    );
    expect(screen.queryByText(/ABC-025/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "展开全部 25 部" }));
    expect(screen.getByText(/ABC-001.*ABC-025/)).toBeTruthy();
  });
});

const span = (record_id: number, start: number) => ({ record_id, start });

const group: UnmaskGroup = {
  key: "word:犯さ/幼さ",
  masked: "●",
  options: ["犯", "幼"],
  words: ["犯さ", "幼さ"],
  suggestion: null,
  reasons: [],
  count: 5,
  pending: 2,
  films: [
    {
      ...film(1),
      record_id: 1,
      state: "llm",
      fill: "幼",
      title: "甲片",
      count: 2,
      spans: [span(1, 2), span(1, 9)],
    },
    { ...film(2), record_id: 2, state: "pending", title: "乙片", spans: [span(2, 2)] },
    {
      ...film(3),
      record_id: 3,
      state: "film_manual",
      fill: null,
      title: "丙片",
      spans: [span(3, 2)],
    },
    { ...film(3), record_id: 3, state: "pending", title: "丙片", spans: [span(3, 9)] },
  ],
  sample_contexts: [],
};

describe("打码处的一组影片", () => {
  const submitted = vi.fn();
  const showGroup = (value: UnmaskGroup = group) =>
    show(<UnmaskGroupRow group={value} busy={false} spinning={false} onResolve={submitted} />);
  const pick = (name: string) => fireEvent.click(screen.getByRole("radio", { name }));
  const fill = () => fireEvent.click(screen.getByRole("button", { name: "填「幼さ」" }));
  const base = { key: group.key, action: "fill", fill: "幼" };

  beforeEach(() => submitted.mockClear());

  it("按怎么定的分块, 待审在前, 各写处数; 来源写成「字（来源）」", async () => {
    await showGroup();
    const text = document.body.textContent ?? "";
    expect(text).toContain(
      "待审 2 处ABC-002ABC-003大模型判过 2 处ABC-001幼（大模型）2 处单独定过 1 处ABC-003保留打码（单独定）",
    );
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("默认只改待审的那一块; 可换成别的块或整组, 会改到哪些写出来", async () => {
    await showGroup();
    expect(screen.getByText(/^只改「待审 2 处」这一块 \(2 部\)/)).toBeTruthy();
    fill();
    expect(submitted.mock.lastCall?.[0]).toEqual({
      ...base,
      scope: "state",
      state: "pending",
      metadata_ids: [],
      spans: [span(2, 2), span(3, 9)],
    });

    pick("大模型判过的全部");
    fill();
    expect(submitted.mock.lastCall?.[0]).toEqual({
      ...base,
      scope: "state",
      state: "llm",
      metadata_ids: [],
      spans: [span(1, 2), span(1, 9)],
    });

    pick("整组全部");
    expect(
      screen.getByText(
        "会改 4 处: 待审 2 处、大模型判过 2 处; 单独定过的 1 处不动; 以后新进的片也照这次的选择",
      ),
    ).toBeTruthy();
    fill();
    expect(submitted.mock.lastCall?.[0]).toEqual({
      ...base,
      scope: "all",
      state: null,
      metadata_ids: [],
      spans: [span(1, 2), span(1, 9), span(2, 2), span(3, 2), span(3, 9)],
    });
  });

  it("单独定过的那一块可以整块撤销, 待审的没有撤销", async () => {
    await showGroup();
    expect(screen.queryByRole("button", { name: /^撤销/ })).toBeNull();
    pick("单独定过的全部");
    fireEvent.click(screen.getByRole("button", { name: "撤销这些单独判定" }));
    expect(submitted.mock.lastCall?.[0]).toEqual({
      key: group.key,
      action: null,
      fill: null,
      scope: "state",
      state: "film_manual",
      metadata_ids: [],
      spans: [span(3, 2)],
    });
  });

  it("只改勾选的: 每格有番号与片名, 默认不勾、不能提交; 同一部几块里一起亮", async () => {
    await showGroup();
    pick("只改勾选的");
    const boxes = screen.getAllByRole<HTMLInputElement>("checkbox");
    expect(boxes.map((box) => box.checked)).toEqual([false, false, false, false]);
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "填「幼さ」" }).disabled).toBe(
      true,
    );
    const pending = within(screen.getByRole("group", { name: "待审 2 处" }));
    fireEvent.click(pending.getByRole("checkbox", { name: /ABC-003.*丙片/ }));
    const both = screen.getAllByRole<HTMLInputElement>("checkbox", { name: /ABC-003/ });
    expect(both.map((box) => box.checked)).toEqual([true, true]);
    fill();
    expect(submitted.mock.lastCall?.[0]).toEqual({
      ...base,
      scope: "films",
      state: null,
      metadata_ids: [3],
      spans: [span(3, 2), span(3, 9)],
    });
    // 提交成功后清掉勾选, 下一次不会连带改到
    act(() => submitted.mock.lastCall?.[1]());
    expect(both.map((box) => box.checked)).toEqual([false, false]);
  });

  it("没有待审的组默认不选任何一部", async () => {
    const decided = (group.films ?? []).filter((item) => item.state !== "pending");
    await showGroup({ ...group, count: 3, pending: 0, films: decided });
    expect(screen.getByRole<HTMLInputElement>("radio", { name: "只改勾选的" }).checked).toBe(true);
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "填「幼さ」" }).disabled).toBe(
      true,
    );
  });
});

describe("模型打分", () => {
  it("逐个列出候选与分数, 没打分的写无分", async () => {
    await show(<UnmaskScores scores={{ 校: 0.86, 学: 0.83, 中: null }} />);
    expect(screen.getByText("模型打分: 校 86% · 学 83% · 中 无分")).toBeTruthy();
  });
});

describe("打码处的打分型号", () => {
  const span: UnmaskSpan = {
    start: 2,
    end: 3,
    masked: "●",
    context: "女子●生",
    status: "review",
    options: ["中", "高"],
  };
  const record: UnmaskRecordItem = {
    id: 1,
    metadata_id: 1,
    number: "ABC-001",
    title: null,
    field: "title",
    original: "女子●生",
    restored: "女子●生",
    pending: 1,
    created_at: "2026-01-01T00:00:00Z",
  };
  const row = (value: UnmaskSpan) =>
    show(<SpanRow record={record} span={value} decide={() => {}} busy={false} />);

  it("记了型号的处写出来", async () => {
    await row({ ...span, model: "claude-opus-5-5" });
    expect(screen.getByText("打分型号: claude-opus-5-5")).toBeTruthy();
  });

  it("没记的不显示", async () => {
    await row(span);
    expect(screen.queryByText(/打分型号/)).toBeNull();
  });
});

describe("归组里的打分型号", () => {
  const scored: UnmaskGroup = {
    ...group,
    films: [
      {
        metadata_id: 1,
        number: "ABC-001",
        record_id: 1,
        scores: [
          { 犯: 0.6, 幼: 0.3 },
          { 犯: 0.5, 幼: 0.4 },
        ],
        score_models: ["claude-opus-5-5", ""],
      },
    ],
  };

  it("记了型号的处写出来, 没记的不写", async () => {
    await show(
      <UnmaskGroupRow group={scored} busy={false} spinning={false} onResolve={() => {}} />,
    );
    expect(screen.getAllByText(/打分型号/)).toHaveLength(1);
    expect(screen.getByText("打分型号: claude-opus-5-5")).toBeTruthy();
  });
});

describe("主模型没作答的处", () => {
  const record = {
    id: 1,
    metadata_id: 1,
    number: "ABC-123",
    title: null,
    field: "title",
    original: "女子●生",
    restored: "女子●生",
    pending: 1,
    created_at: "2026-01-01T00:00:00Z",
  } as UnmaskRecordItem;
  const waiting = {
    start: 2,
    end: 3,
    masked: "●",
    context: "女子●生",
    status: "review",
    options: ["校", "高"],
  } as UnmaskSpan;

  it.each([
    ["zh-CN", "主模型没作答 (未成年词表), 待你定"],
    ["en", "Primary model did not answer (minor word list): your call"],
  ])("%s: 标出来, 别的待审处不标", async (language, label) => {
    await i18n.changeLanguage(language);
    await show(
      <>
        <SpanRow
          record={record}
          span={{ ...waiting, model_unanswered: true }}
          decide={vi.fn()}
          busy={false}
        />
        <SpanRow record={record} span={waiting} decide={vi.fn()} busy={false} />
      </>,
    );
    expect(screen.getAllByText(label)).toHaveLength(1);
  });
});
