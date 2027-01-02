import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { movie } from "./support/manifest";
import { shownNumbers } from "./support/page";

/** UAT · 合集识别: 收录名单、被收录、手动增减、角标与筛选. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-compilation" });

const SELECTION = "XYZ-005";
const CLIPS = "XYZ-003";
const panel = (page: Page) => page.locator("main").getByRole("tabpanel");
const row = (page: Page, number: string) =>
  panel(page).getByRole("row").filter({ hasText: number });

test("精选: 名单、位置与依据都列出来, 点原片过去能看到它被收录", async ({ page, manifest }) => {
  await page.goto(`/meta/${movie(manifest, SELECTION).id}`);
  await expect(page.locator("main").getByRole("tab", { name: /^收录/ })).toHaveAttribute(
    "aria-selected",
    "true",
  );
  await expect(page.getByText("精选总集编 · 3 部")).toBeVisible();
  await expect(page.getByText("原片都在库里", { exact: true })).toBeVisible();
  await expect(row(page, "ABC-007")).toContainText("30:00 – 1:00:00");
  await expect(row(page, "ABC-007")).toContainText("声纹对上");
  await expect(row(page, "ABC-008")).toContainText("推断");

  await row(page, "ABC-006").getByRole("link", { name: "ABC-006" }).click();
  await expect(page.getByText("这部片被 1 部合集收录")).toBeVisible();
  await expect(row(page, SELECTION)).toContainText("精选总集编");
});

test("名单可以改: 去掉、恢复、确认可能的、手动添加, 刷新后还在", async ({ page, manifest }) => {
  await page.goto(`/meta/${movie(manifest, SELECTION).id}`);
  await row(page, "ABC-008").getByRole("button", { name: "ABC-008 的操作" }).click();
  await page.getByRole("menuitem", { name: "去掉" }).click();
  await expect(page.getByText("收录了 2 部影片")).toBeVisible();

  await page.getByRole("button", { name: "已去掉 1 部" }).click();
  await row(page, "ABC-008").getByRole("button", { name: "恢复" }).click();
  await expect(page.getByText("收录了 3 部影片")).toBeVisible();

  await page.getByRole("button", { name: /^可能还收录了 1 部/ }).click();
  await row(page, "ABC-002").getByRole("button", { name: "确认收录" }).click();
  await expect(page.getByText("收录了 4 部影片")).toBeVisible();

  await page.getByRole("button", { name: "手动添加" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("textbox", { name: "番号" }).fill("NEW-001");
  await dialog.getByRole("button", { name: "添加", exact: true }).click();
  await expect(dialog).toBeHidden();
  await expect(row(page, "NEW-001")).toContainText("手动确认");
  await page.reload();
  await expect(page.getByText("收录了 5 部影片")).toBeVisible();
  await expect(row(page, "ABC-002")).toContainText("手动确认");
  await expect(row(page, "NEW-001")).toContainText("不在库");
});

// 合成数据里这些片的视频不在盘上: 这时核对请求不记做完 (ede346121), 按钮一直停在「正在核对」.
test("用声纹重新核对: 马上开始; 视频不在就一直等着, 原因在「转码」页", async ({
  page,
  manifest,
}) => {
  await page.goto(`/meta/${movie(manifest, SELECTION).id}`);
  await page.getByRole("button", { name: "用声纹重新核对" }).click();
  await expect(page.getByText(/^开始用声纹核对/)).toBeVisible();
  await expect(page.getByRole("button", { name: "正在用声纹核对…" })).toBeDisabled();

  await page.goto("/settings?section=transcode");
  await expect(page.getByText("声纹 (识别总集编用)")).toBeVisible();
  const status = page.getByTestId("sound-status");
  await status.getByText(/个文件取不出声音/).click({ timeout: 30_000 });
  await expect(status.getByText(/视频不在/).first()).toBeVisible();
  await expect(page.getByRole("switch", { name: "转码时取声纹" })).toBeChecked();
});

test("不是合集的片从「更多」里添加, 加完就有「收录」页签; 填自己的番号会说明原因", async ({
  page,
  manifest,
  issues,
}) => {
  issues.allowHttp(422, /compilations/);
  await page.goto(`/meta/${movie(manifest, "ABC-005").id}`);
  await expect(page.locator("main").getByRole("tab", { name: /^收录/ })).toHaveCount(0);
  await page.locator("main").getByRole("button", { name: "更多", exact: true }).click();
  await page.getByRole("menuitem", { name: "添加收录的影片" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("textbox", { name: "番号" }).fill("ABC-005");
  await dialog.getByRole("button", { name: "添加", exact: true }).click();
  await expect(page.getByText("影片不能收录自己")).toBeVisible();
  await dialog.getByRole("textbox", { name: "番号" }).fill("ABC-004");
  await dialog.getByRole("button", { name: "添加", exact: true }).click();
  await expect(page.locator("main").getByRole("tab", { name: /^收录/ })).toBeVisible();
});

test("片库按合集筛选, 条件写进地址, 清掉后恢复", async ({ page }) => {
  await page.goto("/meta?view=list");
  await page.getByRole("button", { name: "筛选", exact: true }).click();
  const kinds = page.getByRole("radiogroup", { name: "种类", exact: true });
  await kinds.getByText("短片合并", { exact: true }).click();
  await expect.poll(() => shownNumbers(page)).toEqual([CLIPS]);
  await page.reload();
  await expect.poll(() => shownNumbers(page)).toEqual([CLIPS]);
  await expect(page.getByText("合集: 短片合并")).toBeVisible();
});
