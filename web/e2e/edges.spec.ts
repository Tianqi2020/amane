import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { shelfMovies, shelfPageLength } from "./support/manifest";
import { settle, shownNumbers } from "./support/page";
import { PAGE_URLS, resolveUrl } from "./support/routes";
import { toSearch } from "./support/search";

/**
 * 边界与异常输入: 奇怪的搜索词、手改坏的地址、不存在的条目、窄屏、接口失败. 要求都一样: 页面不崩,
 * 并且给出说得通的结果 (没有匹配就说没有, 条目不存在就说不存在), 不留一片空白.
 */

test.describe.configure({ mode: "parallel" });

const NO_MATCH = "暂无影片记录";
/** 参数校验不通过时 React 会把错误写进控制台, 页面本身已经接住. */
const INVALID_PARAMS = /"path": \[/;

/**
 * 正文里的字数. 要配合 `expect.poll` 用, 不能只读一次: `settle` 超时后页面可能还在加载, 尤其是参数不合法时, 本页先换一次
 * 地址, 路由代码取回来之前正文区是空的 (机器忙时超过几秒).
 */
async function mainTextLength(page: Page): Promise<number> {
  return (await page.locator("main").innerText()).trim().length;
}

/**
 * 同上, 但不算实底提示框: 全局提醒横幅是这一种, 与页面内容无关, 页面整个空白时它们也能让正文「有字」.
 * 浅色提示框算数: 有的页面内容就是一条提示.
 */
async function pageTextLength(page: Page): Promise<number> {
  const main = page.locator("main");
  let text = await main.innerText();
  const banners = main.locator('[role="alert"][data-variant="filled"]');
  for (const banner of await banners.allInnerTexts()) text = text.replace(banner, "");
  return text.trim().length;
}

// 搜索词里的通配符、引号等都要按字面处理: 合成数据的番号与标题里没有这些字符, 因此都不该有结果.
for (const [name, term] of [
  ["百分号", "%"],
  ["下划线", "_"],
  ["单引号", "'"],
  ["双引号", '"'],
  ["反斜杠", "\\"],
  ["星号", "*"],
  ["脚本标签", "<script>alert(1)</script>"],
  ["表情", "🎬"],
  ["SQL 片段", "' OR 1=1 --"],
  ["超长文本", "长".repeat(500)],
  ["未闭合括号", "(标题"],
] as const) {
  test(`片库搜索 ${name}`, async ({ page, manifest }) => {
    await page.goto("/meta?view=list");
    await expect.poll(() => shownNumbers(page)).toHaveLength(shelfPageLength(manifest));
    await page.locator("main").getByPlaceholder("搜索番号、标题、演员…").fill(term);
    await expect(page.getByText(NO_MATCH)).toBeVisible();
    expect(await shownNumbers(page)).toEqual([]);
  });
}

test("片库搜索 只有空格等于没搜", async ({ page, manifest }) => {
  await page.goto("/meta?view=list");
  await expect.poll(() => shownNumbers(page)).toHaveLength(shelfPageLength(manifest));
  const box = page.locator("main").getByPlaceholder("搜索番号、标题、演员…");
  const keyword = () => new URL(page.url()).searchParams.get("q");
  // 首尾空格不算进搜索词, 框里正在打的内容不动.
  await box.fill(" ABC-005 ");
  await expect.poll(() => shownNumbers(page)).toEqual(["ABC-005"]);
  await expect.poll(keyword).toBe("ABC-005");
  await expect(box).toHaveValue(" ABC-005 ");
  // 改成只有空格: 等到地址里的搜索词撤掉 (防抖已过) 再看列表, 免得读到旧结果就算过.
  await box.fill("   ");
  await expect.poll(keyword).toBeNull();
  await expect.poll(() => shownNumbers(page)).toHaveLength(shelfPageLength(manifest));
  await expect(box).toHaveValue("   ");
});

// 手改坏或从旧书签带来的参数: 认不出的一律当没给, 列出全部影片.
for (const query of [
  "?view=nope",
  "?page=-1",
  "?page=abc",
  "?sort_by=nope",
  "?order=sideways",
  "?has_files=maybe",
  "?has_files=true",
  "?vr=1",
  "?discarded=yes",
  "?tag_id=abc",
  "?tag_id=-5",
  "?studio_id=%5B%22x%22%5D",
  "?favorite=nope",
  "?tab=nope",
  "?content_type=nope",
  "?match_any=nope",
  "?seed=-1&sort_by=random",
  "?saved_query_id=0",
  "?missing=nope",
]) {
  test(`片库地址参数不合法 ${query}`, async ({ page, issues }) => {
    issues.allowConsole(INVALID_PARAMS);
    await page.goto(`/meta${query}`);
    await settle(page);
    await expect(page.getByRole("heading", { name: "片库", level: 2 })).toBeVisible();
    await expect(page.getByRole("tab", { name: "影片" })).toBeVisible();
  });
}

test("地址里坏掉的参数只丢它自己, 其余条件保留", async ({ page, issues }) => {
  issues.allowConsole(INVALID_PARAMS);
  await page.goto(`/meta${toSearch({ view: "list", q: "XYZ", sort_by: "nope" })}`);
  await expect(page.getByText("网址里的参数 sort_by 无效, 已忽略")).toBeVisible();
  await expect.poll(() => shownNumbers(page)).not.toHaveLength(0);
  for (const number of await shownNumbers(page)) expect(number).toContain("XYZ");
});

test("手写成 true 的筛选参数照常生效", async ({ page, manifest, issues }) => {
  issues.allowConsole(INVALID_PARAMS);
  await page.goto("/meta?view=list&has_files=true");
  const expected = shelfMovies(manifest).filter((m) => m.library_ids.length > 0).length;
  await expect.poll(async () => (await shownNumbers(page)).length).toBe(Math.min(expected, 24));
});

// 每个页面都带上一串认不出的参数打开: 正文照常, 侧栏还在.
const GARBAGE = "sort_by=__bad__&order=__bad__&view=__bad__&page=-1&status=__bad__&state=__bad__";
for (const url of Object.values(PAGE_URLS).flat()) {
  test(`参数乱写也能打开 ${url}`, async ({ page, manifest, issues }) => {
    issues.allowConsole(INVALID_PARAMS);
    const target = resolveUrl(url, manifest);
    await page.goto(`${target}${target.includes("?") ? "&" : "?"}${GARBAGE}`);
    await settle(page);
    await expect(page.locator("nav").getByRole("link", { name: "片库" })).toBeVisible();
    await expect.poll(() => pageTextLength(page), `正文是空的: ${url}`).toBeGreaterThan(0);
  });
}

// 停在一个空的第 999 页等于让人以为列表是空的: 地址里的页码要退回末页.
// 不列的: 海报视图 (往下滚动加载, 不看页码)、本来就按总页数取值的系列补全.
for (const url of [
  "/meta?view=list",
  "/meta?tab=series&view=list",
  "/actors?view=list",
  "/catalog/studio",
  "/catalog/studio?view=grid",
  "/catalog/studio?view=cloud",
  "/tasks",
  "/tasks?view=tasks",
  "/feeds",
  "/feeds/sources",
  "/forum-links",
  "/forum-links?tab=tracking",
  "/libraries/{library:媒体库 1}",
  "/saved-queries/1",
  ...[
    "nfo",
    "series",
    "duplicates",
    "identity",
    "facetDedup",
    "costars",
    "unmask",
    "unresolved",
    "images",
  ].map((tab) => `/nfo-reviews?tab=${tab}`),
]) {
  test(`页码超出范围时退回末页 ${url}`, async ({ page, manifest }) => {
    const target = resolveUrl(url, manifest);
    await page.goto(`${target}${target.includes("?") ? "&" : "?"}page=999`);
    await expect.poll(() => new URL(page.url()).searchParams.get("page")).not.toBe("999");
    await settle(page);
  });
}

test("退回末页不挡住浏览器后退", async ({ page }) => {
  await page.goto("/actors");
  await settle(page);
  await page.goto("/meta?view=list&page=999");
  await expect.poll(() => new URL(page.url()).searchParams.get("page")).not.toBe("999");
  await page.goBack();
  await expect(page).toHaveURL(/\/actors/);
});

test("片库页码超出范围", async ({ page }) => {
  await page.goto(`/meta${toSearch({ view: "list", page: 999 })}`);
  await settle(page);
  await expect(page.getByRole("heading", { name: "片库", level: 2 })).toBeVisible();
  // 停在一个空的第 999 页等于让人以为片库是空的.
  await expect.poll(() => shownNumbers(page)).not.toHaveLength(0);
});

for (const [name, url, status] of [
  ["不存在的影片", "/meta/999999", 404],
  ["不存在的演员", "/actors/999999", 404],
  ["不存在的分类条目", "/catalog/studio/999999", 404],
  ["不存在的媒体库", "/libraries/999999", 404],
  ["不存在的查询预设", "/saved-queries/999999", 404],
  ["不存在的系列清单", "/series-gaps/catalog/999999", 404],
  ["影片编号不是数字", "/meta/abc", 422],
  ["演员编号不是数字", "/actors/abc", 422],
  ["媒体库编号不是数字", "/libraries/abc", 422],
  ["不认识的分类种类", "/catalog/nope", 422],
  ["不认识的设置分页", "/settings?section=nope", 404],
  ["不认识的系统分页", "/system?tab=nope", 404],
  ["不认识的审核分页", "/nfo-reviews?tab=nope", 404],
  ["不存在的页面", "/no-such-page", 404],
] as const) {
  test(`打开${name}`, async ({ page, issues }) => {
    issues.allowHttp(status, /.*/);
    await page.goto(url);
    await settle(page);
    // 正文里要有内容可看 (提示、返回入口或退回的默认分页), 不能是空白.
    await expect.poll(() => mainTextLength(page), `正文是空的: ${url}`).toBeGreaterThan(0);
  });
}

for (const url of Object.values(PAGE_URLS).flat()) {
  test(`窄屏 390px 不横向溢出 ${url}`, async ({ page, manifest }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(resolveUrl(url, manifest));
    await settle(page);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow, "页面整体可以左右拖动").toBeLessThanOrEqual(1);
  });
}

for (const [name, url, api] of [
  ["片库", "/meta?view=list", "**/api/metadata?*"],
  ["片库海报", "/meta", "**/api/metadata?*"],
  ["演员", "/actors", "**/api/actors?*"],
  ["任务", "/tasks", "**/api/tasks/groups*"],
  ["分类", "/catalog/studio", "**/api/facets/**"],
  ["媒体库", "/libraries", "**/api/libraries*"],
  ["设置", "/settings", "**/api/config"],
] as const) {
  test(`接口失败时${name}页不空白`, async ({ page, issues }) => {
    issues.allowHttp(500, /.*/);
    await page.route(api, (route) =>
      route.fulfill({
        status: 500,
        contentType: "application/json",
        body: '{"detail":"测试故意失败"}',
      }),
    );
    await page.goto(url);
    await settle(page);
    await expect.poll(() => mainTextLength(page), `正文是空的: ${url}`).toBeGreaterThan(0);
  });
}
