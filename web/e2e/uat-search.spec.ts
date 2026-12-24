import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { movie } from "./support/manifest";
import { settle } from "./support/page";

/** UAT · 顶栏搜索 (影片、演员、设置、页面) 与设置页的搜索. 只读. */

const PHONE = { width: 390, height: 844 };
const box = (page: Page) =>
  page.getByRole("textbox", { name: "搜索影片、演员、分类、设置与页面" }).filter({ visible: true });
/** 下拉里的结果; 第一项「在片库里找」不是. */
const option = (page: Page, text: string) =>
  page.getByRole("option").filter({ hasText: text, hasNotText: "在片库里找" });
const path = (page: Page) => new URL(page.url()).pathname;

test("顶栏搜演员: 在片库、影片详情与手机上都能搜到并打开", async ({ page, manifest }) => {
  const actor = "演员 A";
  const id = manifest.facets.actor[actor];
  for (const start of ["/meta", `/meta/${movie(manifest, "ABC-005").id}`, "/settings"]) {
    await page.goto(start);
    await box(page).fill(actor);
    await option(page, actor).first().click();
    await expect.poll(() => path(page)).toBe(`/actors/${id}`);
    await expect(box(page), "选中后清空").toHaveValue("");
  }

  await page.setViewportSize(PHONE);
  await page.goto("/meta");
  await page.locator("header .tabler-icon-search").filter({ visible: true }).click();
  await box(page).fill(actor);
  await option(page, actor).first().click();
  await expect.poll(() => path(page)).toBe(`/actors/${id}`);
  await expect(page.getByTestId("mobile-search")).toHaveCount(0);
});

test("片库自己的搜索框也按演员名找, 结果是这位演员的影片", async ({ page, manifest }) => {
  const actor = "演员 A";
  const expected = manifest.movies.filter((m) => m.actors.includes(actor)).length;
  await page.goto("/meta?view=list");
  await page.locator("main").getByPlaceholder("搜索番号、标题、演员…").fill(actor);
  await expect(page.locator('main tbody a[href^="/meta/"] span')).toHaveCount(expected);
});

test("顶栏搜番号: 直接打开影片; 按回车去片库列出全部对上的", async ({ page, manifest }) => {
  await page.goto("/actors");
  await box(page).fill("ABC-005");
  await option(page, "ABC-005").first().click();
  await expect.poll(() => path(page)).toBe(`/meta/${movie(manifest, "ABC-005").id}`);
  await box(page).fill("XYZ");
  await box(page).press("Enter");
  await expect.poll(() => new URL(page.url()).searchParams.get("q")).toBe("XYZ");
  expect(path(page)).toBe("/meta");
});

test("顶栏搜设置与页面: 设置跳到那一项, 改过名的页面用旧名字也找得到", async ({ page }) => {
  await page.goto("/meta");
  await box(page).fill("预告片默认静音");
  await option(page, "预告片默认静音").click();
  await expect.poll(() => new URL(page.url()).searchParams.get("section")).toBe("ui");
  await expect(page.getByRole("switch", { name: "预告片默认静音" })).toBeInViewport();

  await box(page).fill("插件");
  await option(page, "插件").first().click();
  await expect.poll(() => new URL(page.url()).searchParams.get("section")).toBe("plugins");
});

test("顶栏搜不到时说明; 只有空格不出下拉", async ({ page }) => {
  await page.goto("/meta");
  await box(page).fill("   ");
  await expect(page.getByRole("option")).toHaveCount(0);
  await box(page).fill("zzz没有这个%_");
  await expect(page.getByText("没有对得上的影片、演员、分类、设置或页面")).toBeVisible();
});

const settingsBox = (page: Page) => page.getByTestId("settings-search").filter({ visible: true });
const results = (page: Page) => page.getByTestId("settings-search-results");

for (const { query, name, section, field } of [
  // 名称 / 口语说法 / 选项名 / 设置路径, 各一个.
  {
    query: "预告片默认静音",
    name: "预告片默认静音",
    section: "ui",
    field: "ui.trailer_muted",
  },
  { query: "声音", name: "预告片默认静音", section: "ui", field: "ui.trailer_muted" },
  {
    query: "trailer_keep_days",
    name: "",
    section: "images",
    field: "scraping.trailer_keep_days",
  },
]) {
  test(`设置里搜「${query}」: 点结果跳到那一项`, async ({ page }) => {
    await page.goto("/settings");
    await settingsBox(page).fill(query);
    const hit = results(page).getByRole("button").filter({ hasText: name }).first();
    await hit.click();
    await expect.poll(() => new URL(page.url()).searchParams.get("section")).toBe(section);
    await expect(page.locator(`[data-setting-path="${field}"]`)).toBeInViewport();
    await expect(settingsBox(page)).toHaveValue("");
  });
}

test("设置里搜不到时说明, 清空后回到原来那一页; 刷新留着搜索词", async ({ page }) => {
  await page.goto("/settings?section=nfo");
  await settle(page);
  await settingsBox(page).fill("zzz没有这个");
  await expect(page.getByText("没有找到「zzz没有这个」")).toBeVisible();
  await settingsBox(page).fill("密钥");
  await expect(results(page)).toBeVisible();
  await page.reload();
  await expect(settingsBox(page)).toHaveValue("密钥");
  await expect(results(page)).toBeVisible();
  await settingsBox(page).press("Escape");
  await expect(results(page)).toHaveCount(0);
  await expect(page.locator('[id="nfo.mpaa"]')).toBeVisible();
});
