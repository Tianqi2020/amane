import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { movie } from "./support/manifest";
import { settle, shownNumbers } from "./support/page";

/** UAT · 片库: 找片、收藏、批量弃置、默认视图. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-library" });

const searchBox = (page: Page) => page.locator("main").getByPlaceholder("搜索番号、标题…");
/** 海报卡片上的番号. */
const cardNumbers = (page: Page) =>
  page
    .locator('main a[href^="/meta/"] img[alt]')
    .evaluateAll((images) => images.map((img) => img.getAttribute("alt") ?? ""));

test("搜番号只剩那一部, 清空后恢复", async ({ page, manifest }) => {
  await page.goto("/meta?view=list");
  await expect.poll(() => shownNumbers(page)).toHaveLength(manifest.movies.length);
  await searchBox(page).fill("abc-005");
  await expect.poll(() => shownNumbers(page)).toEqual(["ABC-005"]);
  await searchBox(page).fill("");
  await expect.poll(() => shownNumbers(page)).toHaveLength(manifest.movies.length);
});

test("收藏按钮: 影片与系列都只剩收藏的, 海报与列表一致, 再按恢复", async ({ page, manifest }) => {
  const favorites = manifest.movies
    .filter((m) => m.favorite)
    .map((m) => m.number)
    .toSorted();
  await page.goto("/meta");
  const toggle = page.locator("main").getByRole("button", { name: "收藏", exact: true });
  await toggle.first().click();
  await expect.poll(async () => (await cardNumbers(page)).toSorted()).toEqual(favorites);

  await page.locator("main").getByText("列表", { exact: true }).first().click();
  await expect.poll(async () => (await shownNumbers(page)).toSorted()).toEqual(favorites);

  await page.getByRole("tab", { name: "系列" }).click();
  for (const name of Object.keys(manifest.facets.series)) {
    await expect(page.locator("main").getByText(name, { exact: true })).toHaveCount(
      manifest.favorite_series.includes(name) ? 1 : 0,
    );
  }

  await page.getByRole("tab", { name: "影片" }).click();
  await toggle.first().click();
  await expect.poll(() => shownNumbers(page)).toHaveLength(manifest.movies.length);
});

test("在详情页收藏后, 片库的收藏里能看到; 取消后消失", async ({ page, manifest }) => {
  const target = movie(manifest, "ABC-003");
  const star = page.locator("main").getByRole("button", { name: /收藏/ }).first();
  const favorites = async () => {
    await page.goto(`/meta?view=list&favorite=true`);
    await settle(page);
    return await shownNumbers(page);
  };
  await page.goto(`/meta/${target.id}`);
  await star.click();
  await settle(page);
  expect(await favorites()).toContain(target.number);
  await page.goto(`/meta/${target.id}`);
  await star.click();
  await settle(page);
  expect(await favorites()).not.toContain(target.number);
});

test.describe("批量弃置", () => {
  // ABC-003 有文件; ABC-014 已弃置; XYZ-006 没有视频文件: 只有第一部能弃置.
  const PICKED = ["ABC-003", "ABC-014", "XYZ-006"];

  async function pickInPosters(page: Page): Promise<void> {
    await page.goto("/meta");
    await page.getByRole("button", { name: "选择", exact: true }).click();
    for (const number of PICKED) {
      await page.getByRole("checkbox", { name: `选择 ${number}` }).click();
    }
  }

  test("弹窗列出选中的影片, 弃置不了的自动跳过; 取消不提交", async ({ page }) => {
    const submitted: string[] = [];
    page.on("request", (request) => {
      if (request.method() !== "GET") submitted.push(request.url());
    });
    await pickInPosters(page);
    await page.getByRole("button", { name: "批量弃置" }).click();
    const dialog = page.getByRole("dialog", { name: "批量弃置影片" });
    await expect(dialog.getByText("已弃置, 跳过")).toBeVisible();
    await expect(dialog.getByText("没有视频文件, 跳过")).toBeVisible();
    await expect(dialog.getByRole("button", { name: "弃置 1 部" })).toBeEnabled();
    // 把唯一能弃置的一部也去掉后, 不能提交「弃置 0 部」.
    await dialog.getByRole("checkbox", { name: "ABC-003" }).click();
    await expect(dialog.getByRole("button", { name: "弃置 0 部" })).toBeDisabled();
    await dialog.getByRole("button", { name: "取消" }).click();
    await expect(dialog).toBeHidden();
    expect(submitted).toEqual([]);
  });

  test("确认后只提交能弃置的, 清空选择, 任务页能看到", async ({ page }) => {
    await pickInPosters(page);
    await page.getByRole("button", { name: "批量弃置" }).click();
    const dialog = page.getByRole("dialog", { name: "批量弃置影片" });
    const request = page.waitForRequest(
      (r) => r.method() === "POST" && new URL(r.url()).pathname.endsWith("/discard/batch"),
    );
    await dialog.getByRole("button", { name: "弃置 1 部" }).click();
    expect((await request).postDataJSON().items).toHaveLength(1);
    await expect(page.getByText(/已提交 1 部弃置任务/)).toBeVisible();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole("button", { name: "批量弃置" })).toBeDisabled();
    await page.goto("/tasks");
    await expect(page.locator("main").getByText(/弃置/).first()).toBeVisible();
  });
});

test("设为默认后, 从侧栏进片库就是列表视图", async ({ page }) => {
  await page.goto("/meta?view=list");
  await page.getByRole("button", { name: "设为默认" }).click();
  await settle(page);
  await page.getByRole("link", { name: "演员", exact: true }).click();
  await page.getByRole("link", { name: "片库", exact: true }).click();
  await expect(page.locator("main table")).toBeVisible();
});
