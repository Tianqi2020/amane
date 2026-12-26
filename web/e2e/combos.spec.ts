import { expect, test } from "./support/fixtures";
import {
  facetId,
  LIST_PAGE_SIZE,
  libraryId,
  type Manifest,
  type SeedMovie,
} from "./support/manifest";
import {
  type Combination,
  coveringCombinations,
  type Dimension,
  missingPairs,
} from "./support/combinations";
import { shownNumbers } from "./support/page";
import { toSearch } from "./support/search";

/**
 * 片库筛选与排序的组合: 每个组合打开列表视图, 页面上列出的番号 (含顺序) 与总页数必须等于按合成数据的期望清单
 * (含大片库另加的影片) 算出来的结果. 判据来自 seed 的定义 (scripts/e2e/seed.py), 不来自接口: 接口算错时这里能发现.
 *
 * 语义与后端一致: 同种关联类分类 (标签、演员) 默认「都要有」, 加 match_any 后「有一个就行」;
 * 标量类 (片商、系列) 选多个时总是「有一个就行」; 不同种之间都是「同时满足」.
 */

interface Filter {
  params: (m: Manifest) => Record<string, unknown>;
  keep: (movie: SeedMovie, m: Manifest) => boolean;
  /** 排序维度用: 期望的先后顺序. */
  order?: (a: SeedMovie, b: SeedMovie) => number;
}

const ANY: { label: string; value: Filter } = {
  label: "不限",
  value: { params: () => ({}), keep: () => true },
};

const byNumber = (a: SeedMovie, b: SeedMovie) => a.number.localeCompare(b.number);
const byRelease = (a: SeedMovie, b: SeedMovie) => a.release.localeCompare(b.release);

const DIMENSIONS: Dimension<Filter>[] = [
  {
    name: "排序",
    values: [
      {
        label: "番号升序",
        value: {
          params: () => ({ sort_by: "number", order: "asc" }),
          keep: () => true,
          order: byNumber,
        },
      },
      {
        label: "番号降序",
        value: {
          params: () => ({ sort_by: "number", order: "desc" }),
          keep: () => true,
          order: (a, b) => byNumber(b, a),
        },
      },
      {
        label: "发行日降序",
        value: {
          params: () => ({ sort_by: "release", order: "desc" }),
          keep: () => true,
          order: (a, b) => byRelease(b, a),
        },
      },
      {
        label: "发行日升序",
        value: {
          params: () => ({ sort_by: "release", order: "asc" }),
          keep: () => true,
          order: byRelease,
        },
      },
    ],
  },
  {
    name: "片商",
    values: [
      ANY,
      {
        label: "制作商 1",
        value: {
          params: (m) => ({ studio_id: [facetId(m, "studio", "制作商 1")] }),
          keep: (x) => x.studio === "制作商 1",
        },
      },
      {
        label: "制作商 1 或 3",
        value: {
          params: (m) => ({
            studio_id: [facetId(m, "studio", "制作商 1"), facetId(m, "studio", "制作商 3")],
          }),
          keep: (x) => x.studio === "制作商 1" || x.studio === "制作商 3",
        },
      },
    ],
  },
  {
    name: "标签",
    values: [
      ANY,
      {
        label: "标签 2",
        value: {
          params: (m) => ({ tag_id: [facetId(m, "tag", "标签 2")] }),
          keep: (x) => x.tags.includes("标签 2"),
        },
      },
      {
        label: "标签 2 且 5",
        value: {
          params: (m) => ({ tag_id: [facetId(m, "tag", "标签 2"), facetId(m, "tag", "标签 5")] }),
          keep: (x) => x.tags.includes("标签 2") && x.tags.includes("标签 5"),
        },
      },
      {
        label: "标签 2 或 5",
        value: {
          params: (m) => ({
            tag_id: [facetId(m, "tag", "标签 2"), facetId(m, "tag", "标签 5")],
            match_any: ["tag"],
          }),
          keep: (x) => x.tags.includes("标签 2") || x.tags.includes("标签 5"),
        },
      },
    ],
  },
  {
    name: "演员",
    values: [
      ANY,
      {
        label: "演员 B",
        value: {
          params: (m) => ({ actor_id: [facetId(m, "actor", "演员 B")] }),
          keep: (x) => x.actors.includes("演员 B"),
        },
      },
    ],
  },
  {
    name: "系列",
    values: [
      ANY,
      {
        label: "系列 1",
        value: {
          params: (m) => ({ series_id: [facetId(m, "series", "系列 1")] }),
          keep: (x) => x.series === "系列 1",
        },
      },
    ],
  },
  {
    name: "文件",
    values: [
      ANY,
      {
        label: "有文件",
        value: { params: () => ({ has_files: "true" }), keep: (x) => x.library_ids.length > 0 },
      },
      {
        label: "没有文件",
        value: { params: () => ({ has_files: "false" }), keep: (x) => x.library_ids.length === 0 },
      },
    ],
  },
  {
    name: "VR",
    values: [
      ANY,
      { label: "是", value: { params: () => ({ vr: "true" }), keep: (x) => x.vr } },
      { label: "否", value: { params: () => ({ vr: "false" }), keep: (x) => !x.vr } },
    ],
  },
  {
    name: "媒体库",
    values: [
      ANY,
      {
        label: "媒体库 2",
        value: {
          params: (m) => ({ library_id: [libraryId(m, "媒体库 2")] }),
          keep: (x, m) => x.library_ids.includes(libraryId(m, "媒体库 2")),
        },
      },
    ],
  },
  {
    name: "收藏",
    values: [
      ANY,
      { label: "只看收藏", value: { params: () => ({ favorite: true }), keep: (x) => x.favorite } },
    ],
  },
  {
    name: "合集",
    values: [
      ANY,
      {
        label: "精选",
        value: {
          params: () => ({ compilation_kind: "selection" }),
          keep: (x) => x.compilation?.kind === "selection",
        },
      },
      {
        label: "不是合集",
        value: {
          params: () => ({ compilation_kind: "none" }),
          keep: (x) => x.compilation === null,
        },
      },
    ],
  },
  {
    name: "弃置",
    values: [
      // 不选弃置状态时片库不列弃置的影片 (这里没有搜索词).
      { label: ANY.label, value: { params: () => ({}), keep: (x) => !x.discarded } },
      {
        label: "已弃置",
        value: { params: () => ({ discarded: "true" }), keep: (x) => x.discarded },
      },
      {
        label: "未弃置",
        value: { params: () => ({ discarded: "false" }), keep: (x) => !x.discarded },
      },
    ],
  },
];

/** 每个 PR 跑两两组合; 每晚把 AMANE_E2E_STRENGTH 设为 3 跑三三组合. */
const STRENGTH = Number(process.env.AMANE_E2E_STRENGTH ?? "2");
const COMBINATIONS = coveringCombinations(DIMENSIONS, STRENGTH, 3);

function expectedNumbers(combination: Combination<Filter>, manifest: Manifest): string[] {
  const filters = Object.values(combination).map((picked) => picked.value);
  const order = filters.find((f) => f.order !== undefined)?.order ?? byNumber;
  return [...manifest.movies, ...manifest.bulk]
    .filter((m) => filters.every((f) => f.keep(m, manifest)))
    .toSorted(order)
    .map((m) => m.number);
}

test.describe.configure({ mode: "parallel" });

test("组合覆盖了每两个维度的每两种取值, 且多数组合有结果", ({ manifest }) => {
  expect(missingPairs(DIMENSIONS, COMBINATIONS)).toEqual([]);
  const sizes = COMBINATIONS.map((c) => expectedNumbers(c, manifest).length);
  const nonEmpty = sizes.filter((size) => size > 0).length;
  console.log(`组合 ${sizes.length} 个, 有结果的 ${nonEmpty} 个: ${sizes.join(" ")}`);
  // 三三组合同时设的条件更多, 空结果天然更多 (现有合成数据约 0.56): 只要求过半.
  const least = STRENGTH > 2 ? 0.5 : 0.6;
  expect(nonEmpty / sizes.length, "结果为空的组合太多, 测不出筛选算错").toBeGreaterThan(least);
});

for (const combination of COMBINATIONS) {
  const title = Object.entries(combination)
    .filter(([, picked]) => picked.label !== ANY.label)
    .map(([name, picked]) => `${name}:${picked.label}`)
    .join(" · ");
  test(`片库筛选 ${title}`, async ({ page, manifest }) => {
    const params: Record<string, unknown> = { view: "list" };
    for (const { value } of Object.values(combination))
      Object.assign(params, value.params(manifest));
    const expected = expectedNumbers(combination, manifest);

    await page.goto(`/meta${toSearch(params)}`);
    if (expected.length === 0) {
      await expect(page.getByText("暂无影片记录")).toBeVisible();
    }
    await expect
      .poll(() => shownNumbers(page), { message: "列出的番号与期望不符" })
      .toEqual(expected.slice(0, LIST_PAGE_SIZE));
    // 只比第一页看不出总数算错: 末页页码要对得上, 一页装得下时没有分页.
    const pages = page.locator("main .mantine-Pagination-control").filter({ hasText: /^\d+$/ });
    const total = Math.ceil(expected.length / LIST_PAGE_SIZE);
    if (total > 1) await expect(pages.last()).toHaveText(String(total));
    else await expect(pages).toHaveCount(0);
  });
}
