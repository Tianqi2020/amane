import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { settle } from "./support/page";

/** UAT · 每个页面记住上次的选择. 只改浏览器里的偏好, 不写数据. */

const main = (page: Page) => page.locator("main");
const sidebar = (page: Page, name: string) =>
  page.locator("nav").first().getByRole("link", { name, exact: true });
const param = (page: Page, name: string) => new URL(page.url()).searchParams.get(name);

/** 点侧栏去别的页, 再点回来. */
async function leaveAndReturn(page: Page, name: string): Promise<void> {
  await sidebar(page, "日志与数据").click();
  await expect(main(page).getByRole("heading", { name: "日志与数据" }).first()).toBeVisible();
  await sidebar(page, name).click();
  await settle(page);
}

test("演员: 选了男演员, 离开再进、重新打开程序都还是男演员; 清空后记住的是全部", async ({
  page,
  context,
  manifest,
}) => {
  const names = (gender: string) =>
    manifest.actors.filter((actor) => actor.gender === gender).map((actor) => actor.name);
  const shown = (target: Page, name: string) =>
    main(target).locator('a[href^="/actors/"]').filter({ hasText: name }).first();
  const [man = "", woman = ""] = [names("male")[0], names("female")[0]];

  await page.goto("/actors");
  await expect(shown(page, woman)).toBeVisible();
  await main(page).getByRole("button", { name: "筛选", exact: true }).click();
  const gender = page.getByRole("group", { name: "性别" });
  await gender.getByRole("button", { name: "男", exact: true }).click();
  await gender.getByRole("button", { name: "女", exact: true }).click();
  await page.keyboard.press("Escape");
  await expect(shown(page, man)).toBeVisible();

  await leaveAndReturn(page, "演员");
  await expect(shown(page, man)).toBeVisible();
  await expect(shown(page, woman)).toHaveCount(0);

  const reopened = await context.newPage();
  await reopened.goto("/actors");
  await expect(shown(reopened, man)).toBeVisible();
  await expect(shown(reopened, woman)).toHaveCount(0);
  await reopened.close();

  await main(page).getByRole("button", { name: "清空筛选" }).first().click();
  await expect(shown(page, woman)).toBeVisible();
  await leaveAndReturn(page, "演员");
  await expect(shown(page, woman)).toBeVisible();
  await expect(shown(page, man)).toBeVisible();
});

test("片库: 记住列表视图, 搜索词刷新还在、离开再进就清空", async ({ page }) => {
  await page.goto("/meta");
  await main(page).getByText("列表", { exact: true }).first().click();
  await expect(main(page).locator("table")).toBeVisible();
  await leaveAndReturn(page, "片库");
  await expect(main(page).locator("table")).toBeVisible();

  const search = main(page).getByPlaceholder("搜索").first();
  await search.fill("ABC");
  await expect.poll(() => param(page, "q")).toBe("ABC");
  await page.reload();
  await expect(search).toHaveValue("ABC");
  await leaveAndReturn(page, "片库");
  await expect(search).toHaveValue("");
  await expect(main(page).locator("table")).toBeVisible();
});

test("后退回到的是当时的列表, 不会换成后来的选择", async ({ page }) => {
  await page.goto("/catalog/tag");
  await settle(page);
  await page.goto("/catalog/tag?view=cloud");
  await settle(page);
  await sidebar(page, "日志与数据").click();
  await expect(main(page).getByRole("heading", { name: "日志与数据" }).first()).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(/\/catalog\/tag\?view=cloud$/);
});

test("系列补全: 回到上次的页签, 各页签的筛选各记各的", async ({ page }) => {
  await page.goto("/series-gaps");
  await page.getByRole("tab", { name: "订阅" }).click();
  await settle(page);
  const tab = param(page, "tab");
  expect(tab).not.toBeNull();
  await leaveAndReturn(page, "片库");
  await main(page).getByRole("tab", { name: "系列补全", exact: true }).click();
  await settle(page);
  await expect(page.getByRole("tab", { name: "订阅" })).toHaveAttribute("aria-selected", "true");
  expect(param(page, "tab")).toBe(tab);
});

test("标签链接进片库只按这个标签筛选, 不带上次的筛选, 也不改掉它", async ({ page, manifest }) => {
  const tagId = Object.values(manifest.facets.tag)[0];
  await page.goto("/meta");
  await page.goto("/meta?favorite=true&view=list");
  await settle(page);
  await main(page).getByRole("button", { name: "收藏", exact: true }).first().click();
  await expect.poll(() => param(page, "favorite")).toBeNull();
  await main(page).getByRole("button", { name: "收藏", exact: true }).first().click();
  await expect.poll(() => param(page, "favorite")).toBe("true");

  await page.goto(`/meta?tag_id=[${tagId}]`);
  await settle(page);
  expect(param(page, "favorite")).toBeNull();
  await sidebar(page, "日志与数据").click();
  await sidebar(page, "片库").click();
  await expect.poll(() => param(page, "favorite")).toBe("true");
  expect(param(page, "tag_id")).toBeNull();
});

test("待处理每次从第一个页签开始", async ({ page }) => {
  await page.goto("/nfo-reviews");
  const first = page.getByRole("tab").first();
  await page.getByRole("tab").nth(1).click();
  await expect(first).toHaveAttribute("aria-selected", "false");
  await leaveAndReturn(page, "待处理");
  await expect(first).toHaveAttribute("aria-selected", "true");
});
