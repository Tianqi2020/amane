import { expect, test } from "./support/fixtures";
import { settle, shownNumbers } from "./support/page";

/** UAT · 外壳与各页公共操作: 语言、主题、全局搜索、任务暂停、查询预设. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-shell" });

test("切到英文再切回中文, 刷新后仍记得", async ({ page }) => {
  await page.goto("/meta");
  const languages = page.getByRole("button", { name: "language" });
  await languages.click();
  await page.getByRole("menuitem", { name: "English" }).click();
  await expect(page.getByRole("heading", { name: "Films", level: 2 })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Films", level: 2 })).toBeVisible();
  await languages.click();
  await page.getByRole("menuitem", { name: "简体中文" }).click();
  await expect(page.getByRole("heading", { name: "片库", level: 2 })).toBeVisible();
});

test("主题三档循环, 刷新后仍记得", async ({ page }) => {
  await page.goto("/meta");
  const html = page.locator("html");
  // 测试从浅色开始; 每次点按换到下一档, 按钮显示当前这一档.
  for (const [current, next, scheme] of [
    ["浅色", "深色", "dark"],
    ["深色", "跟随系统", undefined],
    ["跟随系统", "浅色", "light"],
    ["浅色", "深色", "dark"],
  ] as const) {
    await page.getByRole("button", { name: current, exact: true }).click();
    await expect(page.getByRole("button", { name: next, exact: true })).toBeVisible();
    if (scheme !== undefined) {
      await expect(html).toHaveAttribute("data-mantine-color-scheme", scheme);
    }
  }
  await page.reload();
  await expect(html).toHaveAttribute("data-mantine-color-scheme", "dark");
});

test("任务: 暂停后刷新仍是暂停, 恢复后可再暂停", async ({ page }) => {
  await page.goto("/tasks");
  const main = page.locator("main");
  await main.getByRole("button", { name: "暂停", exact: true }).click();
  await expect(main.getByRole("button", { name: "恢复", exact: true })).toBeVisible();
  await page.reload();
  await main.getByRole("button", { name: "恢复", exact: true }).click();
  await expect(main.getByRole("button", { name: "暂停", exact: true })).toBeVisible();
});

test("查询预设: 新建后能打开看数据, 写错的 SQL 说明原因, 删除后消失", async ({ page, issues }) => {
  issues.allowHttp(422, /^\/api\/saved-queries/);
  issues.allowHttp(400, /^\/api\/saved-queries/);
  await page.goto("/saved-queries");
  await page.getByRole("button", { name: "新建预设" }).first().click();
  const dialog = page.getByRole("dialog", { name: "新建预设" });
  const submit = dialog.getByRole("button", { name: /提交|保存|新建|添加/ });
  await expect(submit).toBeDisabled();
  await dialog.getByLabel("名称").fill("测试预设");
  await dialog.getByText("数据", { exact: true }).click();
  await dialog.getByLabel("SQL").fill("delete from movies");
  await submit.click();
  await expect(page.getByRole("alert").last()).toBeVisible();
  await expect(dialog).toBeVisible();
  await dialog.getByLabel("SQL").fill("select 1 as id, '你好' as word");
  await submit.click();
  await expect(dialog).toBeHidden();

  const name = page.locator("main").getByText("测试预设", { exact: true });
  await page.reload();
  await name.click();
  await expect(page.locator("main").getByRole("cell", { name: "你好" })).toBeVisible();

  await page.goBack();
  const card = page.locator("main .mantine-Card-root").filter({ hasText: "测试预设" });
  await card.getByRole("button", { name: "删除预设" }).click();
  await page.getByRole("dialog").getByRole("button", { name: /删除/ }).click();
  await expect(name).toHaveCount(0);
});

test("片库筛选写进地址: 刷新与后退都还原", async ({ page, manifest }) => {
  await page.goto("/meta?view=list");
  await expect.poll(() => shownNumbers(page)).toHaveLength(manifest.movies.length);
  await page.locator("main").getByPlaceholder("搜索番号、标题…").fill("XYZ");
  const expected = manifest.movies.filter((m) => m.number.startsWith("XYZ")).map((m) => m.number);
  const sorted = async () => (await shownNumbers(page)).toSorted();
  await expect.poll(sorted).toEqual(expected.toSorted());
  await page.reload();
  await expect.poll(sorted).toEqual(expected.toSorted());
  await page.locator('main table a[href^="/meta/"]').first().click();
  await expect(page).toHaveURL(/\/meta\/\d+/);
  await settle(page);
  await page.goBack();
  await expect.poll(sorted).toEqual(expected.toSorted());
});
