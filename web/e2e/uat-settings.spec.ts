import type { Locator, Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { settle } from "./support/page";

/**
 * UAT · 设置: 改值、保存、刷新后还在; 放弃、非法值、没保存就离开. 每种字段类型一个代表,
 * 每个字段的边界值在 `src/lib/__tests__/settings-bounds.test.ts`.
 */
test.use({ dataGroup: "uat-settings" });

const saveBar = (page: Page) => page.getByText("有未保存的更改", { exact: true });
const saveButton = (page: Page) => page.getByRole("button", { name: "保存", exact: true });

async function open(page: Page, section: string): Promise<void> {
  await page.goto(`/settings?section=${section}`);
  await expect(page.getByRole("heading", { name: "设置", level: 2 })).toBeVisible();
  await settle(page);
  await expect(saveBar(page)).toBeHidden();
}

/** 表单控件的 id 是「section.字段」. */
const field = (page: Page, path: string): Locator => page.locator(`[id="${path}"]`);

async function save(page: Page): Promise<void> {
  await expect(saveBar(page)).toBeVisible();
  const saved = page.waitForResponse(
    (r) => r.request().method() === "PATCH" && new URL(r.url()).pathname === "/api/config",
  );
  await saveButton(page).click();
  expect((await saved).status()).toBe(200);
  await expect(saveBar(page)).toBeHidden();
}

test("开关: 保存后刷新仍是新值", async ({ page }) => {
  await open(page, "nfo");
  const toggle = field(page, "nfo.write_set");
  const before = await toggle.isChecked();
  await toggle.click({ force: true });
  await save(page);
  await open(page, "nfo");
  expect(await field(page, "nfo.write_set").isChecked()).toBe(!before);
});

test("文字: 保存后刷新仍是新值, 清空也能保存", async ({ page }) => {
  await open(page, "nfo");
  await field(page, "nfo.mpaa").fill("JP-18+ 测试");
  await save(page);
  await open(page, "nfo");
  await expect(field(page, "nfo.mpaa")).toHaveValue("JP-18+ 测试");
  await field(page, "nfo.mpaa").fill("");
  await save(page);
  await open(page, "nfo");
  await expect(field(page, "nfo.mpaa")).toHaveValue("");
});

test("数字: 越界时提示且不能保存, 改回合法值后可以", async ({ page }) => {
  await open(page, "images");
  const days = field(page, "scraping.trailer_keep_days");
  await days.fill("-1");
  await expect(saveBar(page)).toBeVisible();
  await expect(saveButton(page)).toBeDisabled();
  await days.fill("9");
  await expect(saveButton(page)).toBeEnabled();
  await save(page);
  await open(page, "images");
  await expect(field(page, "scraping.trailer_keep_days")).toHaveValue("9");
});

test("多选: 去掉一项, 保存后刷新仍少这一项", async ({ page }) => {
  await open(page, "images");
  const trailer = page.getByRole("checkbox", { name: "预告片", exact: true });
  const before = await trailer.isChecked();
  await trailer.click();
  await save(page);
  await open(page, "images");
  expect(await trailer.isChecked()).toBe(!before);
});

test("放弃更改: 回到原值, 不发请求", async ({ page }) => {
  const patches: string[] = [];
  page.on("request", (r) => {
    if (r.method() === "PATCH") patches.push(r.url());
  });
  await open(page, "nfo");
  const mpaa = field(page, "nfo.mpaa");
  const before = await mpaa.inputValue();
  await mpaa.fill("不该留下");
  await page.getByRole("button", { name: "放弃更改", exact: true }).click();
  await expect(mpaa).toHaveValue(before);
  await expect(saveBar(page)).toBeHidden();
  expect(patches).toEqual([]);
});

test("保存失败时保留改动并说明原因", async ({ page, issues }) => {
  issues.allowHttp(500, /^\/api\/config$/);
  await open(page, "nfo");
  await page.route("**/api/config", (route) =>
    route.request().method() === "PATCH"
      ? route.fulfill({
          status: 500,
          contentType: "application/json",
          body: '{"detail":"测试故意失败"}',
        })
      : route.fallback(),
  );
  await field(page, "nfo.mpaa").fill("失败的值");
  await saveButton(page).click();
  // 原因两处都给: 保存栏里常驻一份, 右上角提示一份 (d2e81a67a).
  await expect(page.locator('p[role="alert"]')).toHaveText("测试故意失败");
  await expect(
    page.locator(".mantine-Notification-description").filter({ hasText: "测试故意失败" }),
  ).toBeVisible();
  await expect(field(page, "nfo.mpaa")).toHaveValue("失败的值");
  await expect(saveBar(page)).toBeVisible();
});

test("依赖项: 三个页签都能用, 自动更新与间隔保存后仍在", async ({ page }) => {
  await open(page, "dependencies");
  const tab = (name: string) => page.getByRole("tab", { name });
  await expect(tab("状态")).toHaveAttribute("aria-selected", "true");
  await expect(
    page.getByRole("tabpanel", { name: "状态" }).getByText("WinRAR", { exact: true }),
  ).toBeVisible();

  await tab("设置").click();
  await field(page, "dependencies.check_every_days").fill("3");
  const ollama = page.getByRole("checkbox", { name: "Ollama", exact: true });
  await ollama.click();
  await save(page);
  await open(page, "dependencies&tab=settings");
  await expect(field(page, "dependencies.check_every_days")).toHaveValue("3");
  await expect(ollama).toBeChecked();

  await field(page, "dependencies.check_every_days").fill("5");
  await tab("日志").click();
  await expect(page.getByText("操作记录", { exact: true })).toBeVisible();
  await tab("设置").click();
  await expect(field(page, "dependencies.check_every_days"), "换页签不丢没保存的值").toHaveValue(
    "5",
  );
});

test.describe("没保存就离开", () => {
  const dialog = (page: Page) => page.getByRole("dialog", { name: "有未保存的更改" });

  test("留在本页: 改动还在; 离开: 真的离开且没有保存", async ({ page }) => {
    await open(page, "nfo");
    const before = await field(page, "nfo.mpaa").inputValue();
    await field(page, "nfo.mpaa").fill("还没保存");
    await page.getByRole("link", { name: "片库", exact: true }).click();
    await dialog(page).getByRole("button", { name: "留在本页" }).click();
    await expect(page).toHaveURL(/\/settings/);
    await expect(field(page, "nfo.mpaa")).toHaveValue("还没保存");

    await page.getByRole("link", { name: "片库", exact: true }).click();
    await dialog(page).getByRole("button", { name: "离开, 不保存" }).click();
    await expect(page).toHaveURL(/\/meta/);
    await open(page, "nfo");
    await expect(field(page, "nfo.mpaa")).toHaveValue(before);
  });

  test("切换设置分页也先问; 一页里两张表单都改了只问一次", async ({ page }) => {
    await open(page, "nfo");
    await field(page, "nfo.mpaa").fill("还没保存");
    await field(page, "nfo.duplicate_check").click({ force: true });
    await page.locator("main .mantine-NavLink-root").filter({ hasText: "媒体服务器" }).click();
    await dialog(page).getByRole("button", { name: "离开, 不保存" }).click();
    await expect(page).toHaveURL(/section=media_server/);
    await expect(dialog(page)).toBeHidden();
  });

  test("没改过就不问", async ({ page }) => {
    await open(page, "nfo");
    await page.getByRole("link", { name: "片库", exact: true }).click();
    await expect(page).toHaveURL(/\/meta/);
    await expect(dialog(page)).toBeHidden();
  });
});

test("模型: 填着具体型号时也能从下拉里换成「最新」, 保存后刷新仍在", async ({ page }) => {
  await open(page, "accounts&block=rulingAccount");
  const model = field(page, "nfo_import.model");
  await model.fill("claude-opus-5-5");
  await model.click();
  await page.getByRole("option", { name: "最新 Sonnet" }).click();
  await expect(model).toHaveValue("claude-sonnet-latest");
  await save(page);
  await open(page, "accounts&block=rulingAccount");
  await expect(field(page, "nfo_import.model")).toHaveValue("claude-sonnet-latest");
});

test("官方 amane 有新版: 顶栏和「本机服务」都提醒, 复制的更新请求写明版本", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const url = "https://github.com/sqzw-x/amane/releases/tag/v99.1.0";
  await page.route("**/api/system/release", (route) =>
    route.fulfill({ json: { current: "0.1.0", latest: "v99.1.0", html_url: url, newer: true } }),
  );
  await page.route("**/api/connections", async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    const item = body.items.find((x: { id: string }) => x.id === "service:amane");
    Object.assign(item, { code: "upstream_newer", actions: ["copy_update", "recheck"] });
    Object.assign(item.params, { latest: "99.1.0", url });
    await route.fulfill({ response, json: body });
  });
  await open(page, "accounts");
  const row = page.getByTestId("connection-row-service:amane");
  await expect(row).toContainText("有新版");
  await row.getByRole("button", { name: "复制更新请求" }).click();
  const copied = () => page.evaluate(() => navigator.clipboard.readText());
  await expect.poll(copied).toContain("把官方 amane v99.1.0 合并进我们的版本");
  await page.evaluate(() => navigator.clipboard.writeText(""));

  await page.getByRole("button", { name: "版本与更新" }).click();
  await expect(page.getByRole("button", { name: "版本与更新" })).toContainText("有新版 99.1.0");
  await page.getByRole("menuitem", { name: "复制更新请求" }).click();
  await expect.poll(copied).toContain(url);
});

test("查不到官方版本时说明, 「重新检查」不出错", async ({ page }) => {
  await open(page, "accounts");
  const row = page.getByTestId("connection-row-service:amane");
  await expect(row).toContainText("没查到官方的最新版");
  await row.getByRole("button", { name: "重新检查" }).click();
  await expect(row.getByRole("button", { name: "重新检查" })).toBeEnabled();
  await expect(row).toContainText("我们基于 v");
  await expect(row.getByRole("button", { name: "修改" })).toHaveCount(0);
});
