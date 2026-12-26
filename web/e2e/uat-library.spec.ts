import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { facetId, movie, seriesNumbers, shelfPageLength } from "./support/manifest";
import { settle, shownNumbers } from "./support/page";
import { toSearch } from "./support/search";

/** UAT · 片库: 找片、收藏、批量弃置、默认视图. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-library" });

const searchBox = (page: Page) => page.locator("main").getByPlaceholder("搜索番号、标题、演员…");
/** 海报卡片上的番号. */
const cardNumbers = (page: Page) =>
  page
    .locator('main a[href^="/meta/"] img[alt]')
    .evaluateAll((images) => images.map((img) => img.getAttribute("alt") ?? ""));

test("搜番号只剩那一部, 清空后恢复", async ({ page, manifest }) => {
  await page.goto("/meta?view=list");
  await expect.poll(() => shownNumbers(page)).toHaveLength(shelfPageLength(manifest));
  await searchBox(page).fill("abc-005");
  await expect.poll(() => shownNumbers(page)).toEqual(["ABC-005"]);
  await searchBox(page).fill("");
  await expect.poll(() => shownNumbers(page)).toHaveLength(shelfPageLength(manifest));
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

  await page.getByRole("tab", { name: "系列", exact: true }).click();
  for (const name of Object.keys(manifest.facets.series)) {
    await expect(page.locator("main").getByText(name, { exact: true })).toHaveCount(
      manifest.favorite_series.includes(name) ? 1 : 0,
    );
  }

  await page.getByRole("tab", { name: "影片" }).click();
  await toggle.first().click();
  await expect.poll(() => shownNumbers(page)).toHaveLength(shelfPageLength(manifest));
});

test("在详情页收藏后, 片库的收藏里能看到; 取消后消失", async ({ page, manifest }) => {
  const target = movie(manifest, "ABC-003");
  const star = page.locator("main").getByRole("button", { name: /收藏/ }).first();
  const favorites = async () => {
    await page.goto(`/meta?view=list&favorite=true`);
    await settle(page);
    return await shownNumbers(page);
  };
  // 点完马上换页会把还没发完的请求打断: 等存好再走.
  const toggle = async () => {
    await page.goto(`/meta/${target.id}`);
    const saved = page.waitForResponse((r) => r.request().method() !== "GET");
    await star.click();
    expect((await saved).ok()).toBe(true);
    await settle(page);
  };
  await toggle();
  expect(await favorites()).toContain(target.number);
  await toggle();
  expect(await favorites()).not.toContain(target.number);
});

test.describe("批量弃置", () => {
  // ABC-003 有文件; ABC-014 已弃置; XYZ-006 没有视频文件: 只有第一部能弃置.
  const PICKED = ["ABC-003", "ABC-014", "XYZ-006"];

  async function pickInPosters(page: Page): Promise<void> {
    // 弃置的影片平时不列出, 搜索结果里才有: 用全部标题共有的词把三部放到一页.
    await page.goto(`/meta${toSearch({ q: "标题" })}`);
    await page.getByRole("button", { name: "多选", exact: true }).click();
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

test.describe("按系列批量弃置", () => {
  const SERIES = "系列 1";
  const main = (page: Page) => page.locator("main");
  const discard = (page: Page) => page.getByRole("button", { name: "批量弃置", exact: true });
  const dialogOf = (page: Page) => page.getByRole("dialog", { name: "批量弃置影片" });

  test("系列页签 · 海报: 一次选中整个系列, 退出多选就清空", async ({ page, manifest }) => {
    const numbers = seriesNumbers(manifest, SERIES);
    await page.goto("/meta?tab=series");
    await page.getByRole("button", { name: "多选", exact: true }).click();
    const whole = page.getByRole("checkbox", { name: `选择系列「${SERIES}」` });
    await whole.click();
    await expect(main(page).getByText(`已选 ${numbers.length} 项`)).toBeVisible();
    // 去掉一部后变半选, 再点补齐.
    await page.getByRole("checkbox", { name: `选择 ${numbers[0] ?? ""}`, exact: true }).click();
    await expect(whole).toHaveJSProperty("indeterminate", true);
    await whole.click();
    await discard(page).click();
    for (const number of numbers) {
      await expect(dialogOf(page).getByRole("checkbox", { name: number })).toBeVisible();
    }
    await dialogOf(page).getByRole("button", { name: "取消" }).click();
    await page.getByRole("button", { name: "退出多选", exact: true }).click();
    await page.getByRole("button", { name: "多选", exact: true }).click();
    await expect(main(page).getByText(/已选/)).toHaveText("已选 0 项");
  });

  test("系列页签 · 列表: 勾选系列后弹窗列出它们的全部影片, 换搜索条件就清空", async ({
    page,
    manifest,
  }) => {
    const names = Object.keys(manifest.facets.series);
    await page.goto("/meta?tab=series&view=list");
    await page.getByRole("checkbox", { name: "全选本页系列" }).click();
    const numbers = names.flatMap((name) => seriesNumbers(manifest, name));
    await expect(main(page).getByText(`这些系列共 ${numbers.length} 部影片`)).toBeVisible();
    await discard(page).click();
    for (const number of numbers) {
      await expect(dialogOf(page).getByRole("checkbox", { name: number })).toBeVisible();
    }
    await dialogOf(page).getByRole("button", { name: "取消" }).click();
    await main(page).getByPlaceholder("搜索系列名…").fill(SERIES);
    await expect(main(page).getByText(/已选/)).toHaveText("已选 0 项");
    await expect(discard(page)).toBeDisabled();
  });

  test("系列详情: 全选后在弹窗里只留一部, 只提交这一部", async ({ page, manifest }) => {
    const numbers = seriesNumbers(manifest, SERIES);
    const kept = numbers.find((number) => {
      const film = movie(manifest, number);
      return film.library_ids.length > 0 && !film.discarded;
    });
    if (kept === undefined) throw new Error(`合成数据的「${SERIES}」里没有能弃置的影片`);
    await page.goto(`/catalog/series/${facetId(manifest, "series", SERIES)}`);
    await page.getByRole("button", { name: "多选", exact: true }).click();
    await page.getByRole("button", { name: `全选这 ${numbers.length} 部` }).click();
    await discard(page).click();
    const dialog = dialogOf(page);
    for (const number of numbers) {
      const box = dialog.getByRole("checkbox", { name: number });
      if (number !== kept && (await box.isEnabled())) await box.click();
    }
    const request = page.waitForRequest(
      (r) => r.method() === "POST" && new URL(r.url()).pathname.endsWith("/discard/batch"),
    );
    await dialog.getByRole("button", { name: "弃置 1 部" }).click();
    expect((await request).postDataJSON().items).toEqual([
      expect.objectContaining({ metadata_id: movie(manifest, kept).id }),
    ]);
    await expect(dialog).toBeHidden();
    await expect(main(page).getByText(/已选/)).toHaveText("已选 0 项");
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
