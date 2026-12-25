import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { settle } from "./support/page";

/** UAT · 转码: 按状态和番号找到一件, 看清转前转后; 挑原档排队; 换进片库要先确认. */
test.use({ dataGroup: "uat-transcode" });

const row = (page: Page, text: string) => page.locator("main tbody tr").filter({ hasText: text });

async function open(page: Page, search = ""): Promise<void> {
  await page.goto(`/transcode${search}`);
  await settle(page);
}

test("队列: 大小、画质、比较的结果都看得到, 按状态和番号筛", async ({ page, manifest }) => {
  const { ready, problem, skipped, pending } = manifest.transcode;
  await open(page);
  await expect(page.getByTestId("transcode-line")).toContainText("已暂停 · 还有 1 件");
  await expect(row(page, ready)).toContainText("画质 93.6");
  await expect(row(page, ready)).toContainText("画质更好");
  await expect(row(page, problem)).toContainText("转好的和原档对不上");

  await page.getByText(/^不值得转 \d+$/).click();
  await expect(row(page, skipped)).toContainText("省得太少");
  await expect(row(page, problem)).toHaveCount(0);

  await page.getByText(/^全部 \d+$/).click();
  await page.getByRole("textbox", { name: "番号" }).fill(pending.toLowerCase());
  await expect(row(page, pending)).toHaveCount(1);
  await expect(page.locator("main tbody tr")).toHaveCount(1);
  await page.reload();
  await settle(page);
  await expect(page.locator("main tbody tr")).toHaveCount(1);
});

test("有问题的重试、省得少的照样转, 都回到排队", async ({ page, manifest }) => {
  const { problem, skipped } = manifest.transcode;
  await open(page);
  await row(page, problem).getByRole("button", { name: "重试" }).click();
  await expect(row(page, problem)).toContainText("排队中");
  await row(page, skipped).getByRole("button", { name: "照样转" }).click();
  await expect(row(page, skipped)).toContainText("排队中");

  await row(page, skipped).getByRole("button", { name: "取消" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "取消" }).last().click();
  await expect(row(page, skipped)).toContainText("已取消");
});

test("挑原档: 没转过的列出来, 改番号后排队", async ({ page, manifest }) => {
  const { original } = manifest.transcode;
  await open(page, "?tab=originals");
  await expect(row(page, original)).toHaveCount(1);
  const add = page.getByRole("button", { name: "排队转码" });
  await expect(add).toBeDisabled();
  await row(page, original).getByRole("checkbox").check();
  await row(page, original).getByRole("textbox").fill("ABC-405");
  await add.click();
  await expect(page.getByText("这里没有还没排过队的原档")).toBeVisible();
  await open(page, "?status=pending");
  await expect(row(page, "ABC-405")).toHaveCount(1);
});

test("换进片库: 确认框写明旧文件去哪, 取消就什么都不做", async ({ page, manifest }) => {
  const { ready, unsent } = manifest.transcode;
  await open(page, "?tab=replace");
  await expect(row(page, unsent)).toHaveCount(0);
  await row(page, ready).getByRole("checkbox").check();
  const replace = page.getByRole("button", { name: "换进片库", exact: true }).first();
  await replace.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("replaced, 不删除");
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).toBeHidden();
  await expect(row(page, ready)).toHaveCount(1);

  await page.getByText(/^换好了, 还没传到 115 \d+$/).click();
  await expect(row(page, unsent)).toHaveCount(1);
  await expect(row(page, ready)).toHaveCount(0);

  await page.getByText(/^已换进片库 \d+$/).click();
  await row(page, unsent).getByRole("button", { name: "换回旧文件" }).click();
  await expect(dialog).toContainText("转好的不会丢");
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).toBeHidden();
  await expect(row(page, unsent)).toHaveCount(1);
});
