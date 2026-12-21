import type { Page } from "@playwright/test";

import { BULK } from "./support/backend";
import { expect, test } from "./support/fixtures";
import { shownNumbers } from "./support/page";
import { toSearch } from "./support/search";

/** 大片库 (每晚跑): 上万部影片时翻页、排序、搜索仍出对的结果, 且每次都在时限内. */
test.skip(BULK === 0, "没设 AMANE_E2E_BULK");
test.describe.configure({ mode: "parallel" });

/** 从打开地址到列出影片的时限. CI 机器慢, 只挡住数量级上的变慢. */
const LIMIT_MS = 8_000;
const bulkNumber = (index: number) => `BULK-${String(index).padStart(5, "0")}`;

async function openWithin(page: Page, params: Record<string, unknown>): Promise<string[]> {
  const started = Date.now();
  await page.goto(`/meta${toSearch({ view: "list", ...params })}`);
  await expect.poll(() => shownNumbers(page), { timeout: LIMIT_MS }).not.toHaveLength(0);
  console.log(`${JSON.stringify(params)}: ${Date.now() - started} ms`);
  return await shownNumbers(page);
}

test("按番号倒序, 第一页从最大的番号开始", async ({ page }) => {
  const shown = await openWithin(page, { sort_by: "number", order: "desc", q: "BULK" });
  expect(shown).toEqual(shown.map((_, at) => bulkNumber(BULK - at)));
});

test("搜索只剩一部", async ({ page }) => {
  expect(await openWithin(page, { q: bulkNumber(BULK) })).toEqual([bulkNumber(BULK)]);
});

test("翻到末页", async ({ page }) => {
  await openWithin(page, { q: "BULK" });
  const pages = page.locator("main .mantine-Pagination-control").filter({ hasText: /^\d+$/ });
  const last = pages.last();
  const label = await last.innerText();
  await last.click();
  await expect(page).toHaveURL(new RegExp(`[?&]page=${label}(&|$)`));
  await expect.poll(() => shownNumbers(page), { timeout: LIMIT_MS }).not.toHaveLength(0);
});

for (const sort of ["release", "title", "studio", "score", "file_count"]) {
  test(`排序 ${sort} 在时限内`, async ({ page }) => {
    await openWithin(page, { sort_by: sort, order: "asc" });
  });
}
