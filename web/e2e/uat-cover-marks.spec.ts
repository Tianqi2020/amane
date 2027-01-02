import type { Locator, Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { settle } from "./support/page";
import { toSearch } from "./support/search";

/** UAT · 封面标记: 设置里改显示与否、位置、大小、颜色, 单个还原、全部还原, 片库和演员页跟着变. */
test.use({ dataGroup: "uat-cover-marks" });

const PHONE = { width: 390, height: 844 };

/** 从默认设置开始, 可以先放几条改过的. */
async function start(page: Page, marks: Record<string, unknown>[] = []): Promise<void> {
  await page.goto("/");
  const response = await page.request.patch("/api/config", {
    data: { ui: { cover_marks: marks } },
    // (fork) 不是点界面发的请求: 标明是自动化浏览器, 测试模式下才放行改设置.
    headers: { "X-Amane-Automated": "1" },
  });
  expect(response.status()).toBe(200);
}

async function open(page: Page): Promise<void> {
  await page.goto("/settings?section=cover_marks");
  await expect(page.getByTestId("cover-marks-page")).toBeVisible();
  await settle(page);
}

/** 等保存设置的那次 PATCH; 给了 `contains` 就只认请求体里带它的那次 (自动保存连着几次时, 前一次的响应可能晚到). */
const saved = (page: Page, contains?: string) =>
  page.waitForResponse(
    (r) =>
      r.request().method() === "PATCH" &&
      new URL(r.url()).pathname === "/api/config" &&
      (contains === undefined || (r.request().postData() ?? "").includes(contains)),
  );
const item = (page: Page, key: string) => page.locator(`[data-mark="${key}"]`);
const pick = (page: Page, key: string) =>
  item(page, key).locator("button[aria-pressed]").first().click();
/** 大预览里的标记; 「实际大小」那一排的不算. */
const inPreview = (page: Page, key: string) =>
  page.locator(`[role="button"][data-cover-mark="${key}"]`);
const inWall = (page: Page, key: string) =>
  page.getByTestId("cover-marks-wall").locator(`[data-cover-mark="${key}"]`);
const onCards = (page: Page, key: string) => page.locator(`main a [data-cover-mark="${key}"]`);
const css = (locator: Locator, name: string) =>
  locator.first().evaluate((el, prop) => getComputedStyle(el).getPropertyValue(prop), name);

test("不显示、位置、大小: 预览和片库马上跟着变, 刷新后还在", async ({ page }) => {
  await start(page);
  await open(page);
  let done = saved(page);
  await item(page, "movie.score").getByRole("button", { name: "不显示「评分」" }).click();
  await done;
  await expect(inPreview(page, "movie.score")).toHaveCount(0);
  await expect(inWall(page, "movie.score")).toHaveCount(0);

  await pick(page, "movie.release");
  const editor = page.getByTestId("cover-mark-editor");
  done = saved(page);
  await editor.getByRole("button", { name: "左上靠里" }).click();
  await editor.getByRole("slider", { name: "大小" }).focus();
  for (let i = 0; i < 4; i++) await page.keyboard.press("ArrowRight");
  await done;
  await expect(editor.getByText("16", { exact: true })).toBeVisible();
  expect(await css(inPreview(page, "movie.release"), "font-size")).toBe("16px");

  await page.reload();
  await expect(item(page, "movie.release")).toContainText("左上靠里");
  await expect(item(page, "movie.score")).toContainText("不显示");

  await page.goto("/meta?view=grid");
  await settle(page);
  await expect(onCards(page, "movie.score")).toHaveCount(0);
  expect(await css(onCards(page, "movie.release"), "font-size")).toBe("16px");
  const card = page
    .locator("main a[href^='/meta/']")
    .filter({ has: page.locator('[data-cover-mark="movie.release"]') });
  const cover = await card.first().boundingBox();
  const mark = await onCards(page, "movie.release").first().boundingBox();
  // 上面固定留着有码 / 无码、破解 / 流出两行.
  expect(cover && mark && mark.y - cover.y, "日期到了封面上部").toBeLessThan(90);
});

test("颜色、字体、只显示图标: 演员封面照着变; 手打到一半的颜色不算", async ({ page }) => {
  await start(page);
  await open(page);
  await page.getByRole("tab", { name: "演员封面" }).click();
  await pick(page, "actor.age");
  const editor = page.getByTestId("cover-mark-editor");
  const background = editor.getByRole("textbox", { name: "底色", exact: true });
  await background.fill("#12");
  expect(await css(inPreview(page, "actor.age"), "background-color")).toBe("rgba(0, 0, 0, 0.72)");
  await background.fill("#123456");
  await background.press("Tab");
  await editor
    .getByRole("combobox", { name: "字体" })
    .or(editor.getByLabel("字体"))
    .first()
    .click();
  await page.getByRole("option", { name: "楷体" }).click();
  await pick(page, "actor.films");
  const done = saved(page, '"icon"');
  await editor.getByText("只图标", { exact: true }).click();
  await done;

  await page.goto("/actors?view=grid");
  await settle(page);
  expect(await css(onCards(page, "actor.age"), "background-color")).toBe("rgba(18, 52, 86, 0.72)");
  expect(await css(onCards(page, "actor.age"), "font-family")).toContain("KaiTi");
  await expect(onCards(page, "actor.films").first()).toHaveText("");
});

for (const [name, viewport] of [
  ["电脑", null],
  ["手机", PHONE],
] as const) {
  test(`${name}: 按住标记拖到别的角; 只点一下不移动`, async ({ page }) => {
    if (viewport) await page.setViewportSize(viewport);
    await start(page);
    await open(page);
    const mark = inPreview(page, "movie.definition");
    await mark.scrollIntoViewIfNeeded();
    await mark.click();
    await expect(page.getByTestId("cover-mark-editor")).toContainText("分辨率");
    await expect(item(page, "movie.definition")).toContainText("左下");

    const from = await mark.boundingBox();
    const cover = await page.locator("[data-cover-preview]").first().boundingBox();
    if (!from || !cover) throw new Error("预览没有显示");
    await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
    await page.mouse.down();
    await page.mouse.move(cover.x + cover.width * 0.6, cover.y + cover.height * 0.5, { steps: 5 });
    await expect(page.locator("[data-zone]")).toHaveCount(8);
    await page.mouse.move(cover.x + cover.width * 0.75, cover.y + 12, { steps: 5 });
    await expect(page.locator('[data-zone="top_right"]')).toHaveAttribute("data-over", "true");
    const done = saved(page);
    await page.mouse.up();
    await done;
    await expect(item(page, "movie.definition")).toContainText("右上");
    await expect(page.locator("[data-zone]")).toHaveCount(0);
    expect(
      await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth),
      "整页不横向滚动",
    ).toBeLessThanOrEqual(0);
  });
}

test("还原一个只动这一个; 全部还原先确认", async ({ page }) => {
  await start(page, [
    { id: "movie.vr", size: 20 },
    { id: "movie.score", visible: false },
    { id: "actor.age", position: "top_left" },
  ]);
  await open(page);
  const all = page.getByRole("button", { name: "全部还原默认" });
  let done = saved(page);
  await item(page, "movie.vr").getByRole("button", { name: "还原「VR」" }).click();
  await done;
  expect(await css(inPreview(page, "movie.vr"), "font-size")).toBe("12px");
  await expect(item(page, "movie.score")).toContainText("不显示");

  await all.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("2 个标记");
  await dialog.getByRole("button", { name: "取消" }).click();
  await expect(item(page, "movie.score")).toContainText("不显示");
  await all.click();
  done = saved(page);
  await dialog.getByRole("button", { name: "还原", exact: true }).click();
  await done;
  await expect(all).toBeDisabled();
  await page.reload();
  await expect(item(page, "movie.score")).toContainText("右上");
  await expect(all).toBeDisabled();
});

test("往前、往后改角里的行; 刚改完就离开也存得下来", async ({ page }) => {
  await start(page);
  await open(page);
  await pick(page, "movie.vr");
  const editor = page.getByTestId("cover-mark-editor");
  for (let i = 0; i < 3; i++) await editor.getByRole("button", { name: "往前" }).click();
  await expect(editor.getByRole("button", { name: "往前" })).toBeDisabled();
  const done = saved(page);
  await page.getByRole("link", { name: "片库" }).first().click();
  await done;
  // 大片库时默认第一页全是新加的影片, 没有 VR: 只看 VR 的.
  await page.goto(`/meta${toSearch({ vr: "true" })}`);
  const card = page
    .locator("main a[href^='/meta/']")
    .filter({ has: page.locator('[data-cover-mark="movie.vr"]') })
    .first();
  await expect(card).toBeVisible();
  const vr = await card.locator('[data-cover-mark="movie.vr"]').boundingBox();
  const cover = await card.boundingBox();
  expect(vr && cover && vr.y - cover.y, "VR 到了第一行").toBeLessThan(12);
});

test("同一行: 拆开后存得下来, 再并回去就不记了", async ({ page }) => {
  await start(page);
  await open(page);
  await pick(page, "movie.censored");
  const editor = page.getByTestId("cover-mark-editor");
  const row = editor
    .getByRole("combobox", { name: "同一行" })
    .or(editor.getByLabel("同一行"))
    .first();
  await expect(row).toHaveValue("和「无码」同一行");
  let done = saved(page);
  await row.click();
  await page.getByRole("option", { name: "单独一行" }).click();
  await done;
  await page.reload();
  await pick(page, "movie.censored");
  await expect(row).toHaveValue("单独一行");

  done = saved(page);
  await row.click();
  await page.getByRole("option", { name: "和「无码」同一行" }).click();
  await done;
  await page.reload();
  await pick(page, "movie.censored");
  await expect(row).toHaveValue("和「无码」同一行");
  await expect(page.getByRole("button", { name: "全部还原默认" })).toBeDisabled();
});

test("同一种标记在每张卡上都在同一处", async ({ page }) => {
  await start(page);
  for (const viewport of [null, PHONE]) {
    if (viewport) await page.setViewportSize(viewport);
    await page.goto("/meta?view=grid");
    await settle(page);
    const places = await page.locator("main a[href^='/meta/']").evaluateAll((cards) => {
      const found: Record<string, Set<number>> = {};
      for (const card of cards) {
        const top = card.getBoundingClientRect().top;
        for (const mark of card.querySelectorAll<HTMLElement>("[data-cover-mark]")) {
          const id = mark.dataset.coverMark ?? "";
          (found[id] ??= new Set()).add(Math.round(mark.getBoundingClientRect().top - top));
        }
      }
      return Object.entries(found).map(([id, tops]) => [id, tops.size] as const);
    });
    expect(places.length).toBeGreaterThan(0);
    expect(places.filter(([, count]) => count > 1)).toEqual([]);
  }
});

/** 两两不相交: 标记互相盖住就看不清了. */
async function overlapping(covers: Locator): Promise<string[]> {
  return await covers.evaluateAll((elements) =>
    elements.flatMap((cover) => {
      const marks = [...cover.querySelectorAll<HTMLElement>("[data-cover-mark]")].map((el) => ({
        id: el.dataset.coverMark ?? "",
        box: el.getBoundingClientRect(),
      }));
      const frame = cover.getBoundingClientRect();
      const out = marks
        .filter(({ box }) => box.left < frame.left - 1 || box.right > frame.right + 1)
        .map(({ id }) => `${id} 出了封面`);
      const crossed = marks.flatMap((a, i) =>
        marks
          .slice(i + 1)
          .filter(
            (b) =>
              a.box.left < b.box.right - 1 &&
              b.box.left < a.box.right - 1 &&
              a.box.top < b.box.bottom - 1 &&
              b.box.top < a.box.bottom - 1,
          )
          .map((b) => `${a.id} 与 ${b.id}`),
      );
      return [...out, ...crossed];
    }),
  );
}

for (const [name, marks] of [
  ["默认", []],
  [
    "都调大",
    ["censored", "vr", "score", "definition", "release", "subtitle"].map((id) => ({
      id: `movie.${id}`,
      size: 18,
    })),
  ],
  [
    "都挤到一个角",
    ["censored", "uncensored", "vr", "definition", "release", "subtitle"].map((id) => ({
      id: `movie.${id}`,
      position: "top_right",
    })),
  ],
] as const) {
  test(`标记不互相盖住, 也不出封面: ${name}`, async ({ page }) => {
    await start(page, [...marks]);
    await open(page);
    expect(await overlapping(page.locator("[data-cover-preview]"))).toEqual([]);
    await page.setViewportSize(PHONE);
    // 重新打开: 改窗口大小时侧栏有收起动画, 中途量到的不是最终宽度.
    await open(page);
    expect(await overlapping(page.locator("[data-cover-preview]"))).toEqual([]);
    await page.goto("/meta?view=grid");
    await settle(page);
    expect(await overlapping(page.locator("main a[href^='/meta/']"))).toEqual([]);
  });
}

test("片库海报墙有直达按钮, 列表视图没有; 搜「角标」也找得到", async ({ page }) => {
  await start(page);
  const link = page.locator('[data-settings-link="cover_marks"]');
  await page.goto("/meta?view=list");
  await settle(page);
  await expect(link).toHaveCount(0);
  for (const from of ["/meta?view=grid", "/actors?view=grid"]) {
    await page.goto(from);
    await link.click();
    await expect(page.getByTestId("cover-marks-page")).toBeVisible();
    await page.goBack();
    await expect(link).toBeVisible();
  }
  await page.goto("/settings");
  await page.getByTestId("settings-search").filter({ visible: true }).fill("封面标记");
  await page.getByTestId("settings-search-results").getByRole("button").first().click();
  await expect(page.getByTestId("cover-marks-page")).toBeVisible();
});
