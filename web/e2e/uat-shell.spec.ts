import { expect, test } from "./support/fixtures";
import { MOVED_PAGES } from "../src/lib/moved-pages";
import { libraryId, shelfPageLength } from "./support/manifest";
import { settle, shownNumbers } from "./support/page";

/** UAT · 外壳与各页公共操作: 侧栏、旧地址、语言、主题、任务暂停、查询预设. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-shell" });

test("侧栏每一项都打开得了, 打开后高亮的就是它, 标题与它同名", async ({ page }) => {
  await page.goto("/meta");
  const sidebar = page.locator("nav").first();
  await expect(sidebar.getByRole("link", { name: "片库", exact: true })).toBeVisible();
  const labels = (await sidebar.getByRole("link").allInnerTexts()).map((text) => text.trim());
  expect(labels.length).toBeGreaterThanOrEqual(12);
  for (const label of labels) {
    await sidebar.getByRole("link", { name: label, exact: true }).click();
    await expect(sidebar.locator('a[data-active="true"]')).toHaveText(label);
    // 助理是对话页, 没有标题.
    if (label === "助理") continue;
    await expect(page.locator("main").getByRole("heading", { name: label }).first()).toBeVisible();
  }
});

for (const moved of MOVED_PAGES) {
  const when = new URLSearchParams({ ...moved.when, from: "e2e" });
  test(`旧地址 ${moved.from}?${when} 打开的是新位置, 后退不会又被带回来`, async ({ page }) => {
    await page.goto("/actors");
    await settle(page);
    await page.goto(`${moved.from}?${when}`);
    // 有的只换参数不换路径, 等到地址不再是旧的.
    await expect
      .poll(() => {
        const { pathname, searchParams } = new URL(page.url());
        const kept = Object.entries(moved.when ?? {}).every(([k, v]) => searchParams.get(k) === v);
        return pathname === moved.from && kept ? "还在旧地址" : pathname;
      })
      .toBe(moved.to);
    const search = new URL(page.url()).searchParams;
    for (const [key, value] of Object.entries(moved.search ?? {})) {
      // 默认分页不写进地址.
      expect([value, null]).toContain(search.get(key));
    }
    expect(search.get("from"), "其余参数要留着").toBe("e2e");
    await settle(page);
    await page.goBack();
    await expect(page).toHaveURL(/\/actors/);
  });
}

test("不存在的页面说明原因, 并能回片库", async ({ page }) => {
  await page.goto("/no-such-page");
  await expect(page.locator("main").getByText(/没有这个页面/)).toBeVisible();
  await page.locator("main").getByRole("link", { name: "打开片库" }).click();
  await expect(page.getByRole("heading", { name: "片库", level: 2 })).toBeVisible();
});

test("设置 › 站点 里能去账号与密钥", async ({ page }) => {
  await page.goto("/settings?section=sites");
  await page
    .locator("main")
    .getByRole("button", { name: /账号与密钥/ })
    .first()
    .click();
  await expect(page).toHaveURL(/section=accounts/);
  await expect(page.locator("main").getByText("TMDB").first()).toBeVisible();
});

test("并成页签的页面之间能来回: 片库与系列补全、助理与查询预设", async ({ page }) => {
  const tab = (name: string) => page.locator("main").getByRole("tab", { name, exact: true });
  const path = () => new URL(page.url()).pathname;
  await page.goto("/meta");
  await tab("系列补全").click();
  await expect.poll(path).toBe("/series-gaps");
  await expect(tab("系列补全")).toHaveAttribute("aria-selected", "true");
  await tab("影片").click();
  await expect.poll(path).toBe("/meta");
  await page.goto("/");
  await tab("查询预设").click();
  await expect.poll(path).toBe("/saved-queries");
  await tab("对话").click();
  await expect.poll(path).toBe("/");
});

test("媒体库的「清理」里能直接去这个库的回收站", async ({ page, manifest }) => {
  const id = libraryId(manifest, "媒体库 1");
  await page.goto(`/libraries/${id}`);
  await page.getByRole("button", { name: "更多操作" }).first().click();
  await page.getByRole("menuitem", { name: "清理…" }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: /回收站/ })
    .click();
  await expect(page).toHaveURL(new RegExp(`/data\\?.*library=${id}`));
  await expect(page.getByRole("radio", { name: "回收站", exact: true })).toBeChecked();
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("切到英文再切回中文, 刷新后仍记得", async ({ page }) => {
  await page.goto("/meta");
  const languages = page.getByRole("button", { name: /^(语言|Language)$/ });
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
  await expect.poll(() => shownNumbers(page)).toHaveLength(shelfPageLength(manifest));
  await page.locator("main").getByPlaceholder("搜索番号、标题、演员…").fill("XYZ");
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
