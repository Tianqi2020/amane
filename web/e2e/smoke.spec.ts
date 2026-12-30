import { expect, test } from "./support/fixtures";
import { expectPageLoaded, settle, sweepViewControls } from "./support/page";
import { PAGE_URLS, resolveUrl, routePatterns } from "./support/routes";

/**
 * 冒烟: 每个页面在合成数据上打开、点遍切换视图的控件, 全程不能有未捕获异常、console.error、接口错误或错误兜底界面.
 * 判据都在 support/fixtures.ts 的 page 夹具里, 每个测试结束时检查.
 */

// 各页互不依赖、不改数据, 拆到各路并行; 每路有自己的后端.
test.describe.configure({ mode: "parallel" });

test("每个页面都登记了要打开的地址", () => {
  const patterns = routePatterns();
  const registered = Object.keys(PAGE_URLS).toSorted();
  expect(
    patterns.filter((p) => !registered.includes(p)),
    "src/routes/ 里有页面没在 e2e/support/routes.ts::PAGE_URLS 登记",
  ).toEqual([]);
  expect(
    registered.filter((p) => !patterns.includes(p)),
    "PAGE_URLS 里登记的页面在 src/routes/ 里已不存在",
  ).toEqual([]);
});

for (const url of Object.values(PAGE_URLS).flat()) {
  test(`打开 ${url}`, async ({ page, issues, manifest }) => {
    await page.goto(resolveUrl(url, manifest));
    await settle(page);
    await expectPageLoaded(page, issues, url);
    const count = await sweepViewControls(page, issues);
    const summary = `页签 ${count.tabs} · 分段 ${count.segments} · 菜单 ${count.menus} · 选择框 ${count.selects} · 导航 ${count.navs}`;
    test.info().annotations.push({ type: "控件", description: summary });
    console.log(`${url}: ${summary}`);
  });
}
