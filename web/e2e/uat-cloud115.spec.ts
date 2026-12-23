import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { settle } from "./support/page";

/** UAT · 115 网盘 › 原版核实: 没登录时不能开始; 有问题的按状态找出来处理; 认不出番号的填上再做. */
test.use({ dataGroup: "uat-cloud115" });

const row = (page: Page, text: string) => page.locator("main tbody tr").filter({ hasText: text });

async function open(page: Page, search = ""): Promise<void> {
  await page.goto(`/cloud115?tab=originals${search}`);
  await settle(page);
}

async function choose(page: Page, text: string, action: string): Promise<void> {
  await row(page, text).getByRole("button", { name: "更多操作" }).click();
  await page.getByRole("menuitem", { name: action, exact: true }).click();
}

test("没登录 115: 说明原因, 不能开始", async ({ page }) => {
  await open(page);
  await expect(page.getByText(/^还不能开始: /)).toBeVisible();
  await expect(page.getByRole("button", { name: "开始", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "先做 3 份" })).toBeDisabled();
});

test("有问题的: 按状态筛出, 标为不再管, 再放回去做", async ({ page, manifest }) => {
  const { pending, problem } = manifest.cloud115;
  await open(page);
  await expect(row(page, pending)).toHaveCount(1);
  await page.getByText(/^有问题 \d+$/).click();
  await expect(row(page, problem)).toContainText("时长和标称片长对不上");
  await expect(row(page, pending)).toHaveCount(0);

  await choose(page, problem, "不再管");
  await expect(row(page, problem)).toHaveCount(0);
  await open(page, "&status=ignored");
  await expect(row(page, problem)).toHaveCount(1);

  await choose(page, problem, "重试");
  await expect(row(page, problem)).toHaveCount(0);
  await open(page, "&status=pending");
  await expect(row(page, problem)).toHaveCount(1);
});

test("认不出番号的: 空着不能保存, 填上后回到待处理", async ({ page, manifest }) => {
  const { unnamed } = manifest.cloud115;
  await open(page, "&problem=no_number&status=problem");
  await choose(page, "没认出番号", "填番号再试");
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText(unnamed)).toBeVisible();
  const save = dialog.getByRole("button", { name: "保存", exact: true });
  await dialog.getByRole("textbox").fill("  ");
  await expect(save).toBeDisabled();
  await dialog.getByRole("textbox").fill("ABC-303");
  await save.click();
  await expect(dialog).toBeHidden();
  await open(page, "&status=pending");
  await expect(row(page, "ABC-303")).toHaveCount(1);
});
