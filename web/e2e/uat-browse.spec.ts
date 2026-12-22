import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { shelfMovies } from "./support/manifest";
import { settle } from "./support/page";

/** UAT · 演员、分类、系列补全、媒体库. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-browse" });

/** 演员列表里的名字. */
const actorNames = async (page: Page): Promise<string[]> =>
  (await page.locator('main a[href^="/actors/"]').allInnerTexts())
    .flatMap((text) => text.match(/演员 [A-Z]/g) ?? [])
    .filter((name, index, all) => all.indexOf(name) === index)
    .toSorted();

test("演员: 默认只列女演员, 收藏按钮再收窄", async ({ page, manifest }) => {
  const women = manifest.actors.filter((a) => a.gender === "female");
  const names = (list: typeof women) => list.map((a) => a.name).toSorted();
  await page.goto("/actors");
  await expect.poll(() => actorNames(page)).toEqual(names(women));
  await page.locator("main").getByRole("button", { name: "收藏", exact: true }).first().click();
  await expect.poll(() => actorNames(page)).toEqual(names(women.filter((a) => a.favorite)));
});

test("演员: 点进去看到他的作品, 返回仍在原来的筛选", async ({ page, manifest }) => {
  await page.goto("/actors?favorite=true");
  const before = await expect
    .poll(() => actorNames(page))
    .not.toHaveLength(0)
    .then(() => actorNames(page));
  await page.locator('main a[href^="/actors/"]').filter({ hasText: "演员 A" }).first().click();
  await expect(page.getByRole("heading", { name: "演员 A" })).toBeVisible();
  const works = shelfMovies(manifest).filter((m) => m.actors.includes("演员 A")).length;
  await expect(page.getByText(`出演作品(${works})`)).toBeVisible();
  await page.goBack();
  await expect.poll(() => actorNames(page)).toEqual(before);
});

test("用户标签: 新建、重名提示、删除", async ({ page }) => {
  const name = "测试标签 甲";
  const create = async () => {
    await page.locator("main").getByRole("button", { name: "新建用户标签" }).click();
    const dialog = page.getByRole("dialog", { name: "新建用户标签" });
    await expect(dialog.getByRole("button", { name: "添加" })).toBeDisabled();
    await dialog.getByRole("textbox").fill(name);
    await dialog.getByRole("button", { name: "添加" }).click();
    await expect(dialog).toBeHidden();
  };
  await page.goto("/catalog/user_tag");
  await create();
  await expect(page.getByText("用户标签已创建")).toBeVisible();
  const row = page.locator("main tr").filter({ hasText: name });
  await expect(row).toBeVisible();
  await create();
  await expect(page.getByText("用户标签已存在")).toBeVisible();
  await expect(row).toHaveCount(1);
  await row.getByRole("button", { name: "删除" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "删除" }).click();
  await expect(row).toHaveCount(0);
});

test("系列补全: 新片标为已读后不再提醒, 退订后不在订阅里", async ({ page }) => {
  await page.goto("/series-gaps?tab=new");
  await settle(page);
  await expect(page.locator("main").getByText("ABC-091").first()).toBeVisible();
  await page.locator("main").getByRole("button", { name: "全部已读", exact: true }).click();
  await expect(page.getByText("订阅的系列暂时没有新片")).toBeVisible();
  await page.reload();
  await expect(page.getByText("订阅的系列暂时没有新片")).toBeVisible();

  await page.getByRole("tab", { name: "订阅" }).click();
  await page.locator("main").getByRole("checkbox", { name: "全选" }).click();
  await page.getByRole("button", { name: "移出订阅 (1)" }).click();
  await expect(page.getByText("已取消订阅")).toBeVisible();
  await expect(page.locator("main").getByText("未订阅", { exact: true }).last()).toBeVisible();
});

test("媒体库: 路径不对时说明原因并留住已填内容, 取消不新建", async ({ page, issues }) => {
  issues.allowHttp(400, /^\/api\/libraries$/);
  issues.allowHttp(403, /^\/api\/libraries$/);
  issues.allowHttp(422, /^\/api\/libraries$/);
  await page.goto("/libraries");
  const names = page.locator("main").getByText(/^媒体库 \d$/);
  await expect(names).toHaveCount(2);
  await page.locator("main").getByRole("button", { name: "添加", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "添加" });
  await expect(dialog.getByRole("button", { name: "保存", exact: true })).toBeDisabled();
  await dialog.getByRole("textbox", { name: "名称" }).fill("不该出现");
  await dialog.getByRole("textbox", { name: /路径/ }).first().fill("/etc/不在允许范围");
  await dialog.getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.locator(".mantine-Notifications-root").getByRole("alert")).toBeVisible();
  await expect(dialog.getByRole("textbox", { name: "名称" })).toHaveValue("不该出现");
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(dialog).toBeHidden();
  await page.reload();
  await expect(names).toHaveCount(2);
});
