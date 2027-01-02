import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { settle } from "./support/page";

/** UAT · 待处理各分页各处理一条, 以及论坛链接与追踪. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-reviews" });

interface ReviewCase {
  /** 点了按钮还要在确认框里确认. */
  asks?: boolean;
  tab: string;
  /** 处理它要点的按钮. */
  action: string;
  /** 处理完去哪个状态里找得到它; 没有「已处理」视图的分页为 null. */
  doneView: string | null;
}

const CASES: ReviewCase[] = [
  { tab: "nfo", action: "用网上", doneView: "已处理", asks: true },
  { tab: "series", action: "以文件夹为准", doneView: "已处理" },
  { tab: "duplicates", action: "两个都留", doneView: "已处理" },
  { tab: "identity", action: "是同一部片", doneView: "已处理" },
  { tab: "costars", action: "驳回", doneView: "已驳回" },
  { tab: "images", action: "保持现状", doneView: "已处理" },
];

const panel = (page: Page) => page.locator("main").getByRole("tabpanel");

for (const { tab, action, doneView, asks } of CASES) {
  test(`待审 ${tab}: ${action}, 刷新后不再出现`, async ({ page, manifest }) => {
    const number = manifest.reviews[tab];
    if (number === undefined) throw new Error(`合成数据里 ${tab} 分页没有待审`);
    const item = panel(page).getByText(number, { exact: true });
    await page.goto(`/nfo-reviews?tab=${tab}`);
    await expect(item.first()).toBeVisible();
    await panel(page).getByRole("button", { name: action, exact: true }).click();
    // (fork) 会锁定字段、可能排整理的处理先问
    if (asks) await page.getByRole("dialog").getByRole("button", { name: "确认" }).click();
    await expect(item).toHaveCount(0);
    await page.reload();
    await settle(page);
    await expect(item).toHaveCount(0);
    if (doneView !== null) {
      await panel(page).getByText(doneView, { exact: true }).first().click();
      await expect(item.first()).toBeVisible();
    }
  });
}

test("待审 分类重名: 不是同一个, 两种写法都还在", async ({ page, manifest }) => {
  await page.goto("/nfo-reviews?tab=facetDedup");
  for (const name of manifest.dedup_names)
    await expect(panel(page).getByText(name).first()).toBeVisible();
  await panel(page).getByRole("button", { name: "不是同一个", exact: true }).click();
  await expect(panel(page).getByRole("button", { name: "不是同一个", exact: true })).toHaveCount(0);
  await page.goto("/catalog/studio");
  for (const name of manifest.dedup_names)
    await expect(page.locator("main tr").filter({ hasText: name })).toHaveCount(1);
});

test("待审 打码还原: 没选字不能填入, 判定后可以撤销", async ({ page, manifest }) => {
  const number = manifest.reviews.unmask;
  if (number === undefined) throw new Error("合成数据里没有打码待审");
  await page.goto("/nfo-reviews?tab=unmask");
  const row = panel(page).locator("tbody tr").filter({ hasText: number });
  await expect(row.getByRole("button", { name: "填入", exact: true })).toBeDisabled();
  await row.getByRole("button", { name: "填「眠」" }).click();
  // 库里的值由重刮按判定重新生成, 测试后端不跑任务, 所以这条仍在待审, 但已记下判定、能撤销.
  await expect(page.getByText("已记下判定, 这部已排队按缓存重刮")).toBeVisible();
  const undo = row.getByRole("button", { name: "撤销人工判定" });
  await page.reload();
  await expect(undo).toBeVisible();
  await undo.click();
  await expect(undo).toHaveCount(0);
});

test("论坛链接: 没填番号不能添加, 添加后进追踪列表", async ({ page, manifest }) => {
  const main = page.locator("main");
  await page.goto("/forum-links");
  await expect(main.getByText(manifest.forum.number).first()).toBeVisible();
  const input = main.getByPlaceholder("输入番号, 多个用空格或逗号隔开");
  const add = main.getByRole("button", { name: "添加并搜索" });
  await expect(add).toBeDisabled();
  await input.fill("  , ");
  await expect(add).toBeDisabled();
  await input.fill("ABC-201, ABC-202 ABC-201");
  await add.click();
  await expect(page.getByText(/^已添加 2 个番号/)).toBeVisible();
  await main.getByRole("tab", { name: "追踪列表" }).click();
  for (const number of ["ABC-201", "ABC-202"])
    await expect(main.locator("tbody tr").filter({ hasText: number })).toHaveCount(1);
});

test("论坛追踪: 移除要确认, 取消不动, 确认后不再自动找", async ({ page, manifest }) => {
  await page.goto("/forum-links?tab=tracking");
  const row = page.locator("main tbody tr").filter({ hasText: manifest.forum.tracked });
  await expect(row).toHaveCount(1);
  const dialog = page.getByRole("dialog");
  await row.getByRole("button").click();
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).toBeHidden();
  await expect(row).toHaveCount(1);
  await row.getByRole("button").click();
  await dialog.locator("button").last().click();
  await expect(row).toHaveCount(0);
  await page.reload();
  await settle(page);
  await expect(row).toHaveCount(0);
});
