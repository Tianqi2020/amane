import { expect, type Locator, type Page } from "@playwright/test";

import type { PageIssues } from "./fixtures";

/** 网络检测页一直在探测, 等不到网络空闲; 超过这个时长就按已加载处理, 判断交给具体元素. */
const SETTLE_TIMEOUT_MS = 3_000;
/** 单个控件的操作上限: 控件在点别的控件后消失 (重新渲染) 时跳过它, 不拖到整条测试超时. */
const ACTION_TIMEOUT_MS = 3_000;

export async function settle(page: Page): Promise<void> {
  await page.waitForLoadState("domcontentloaded");
  await page.waitForLoadState("networkidle", { timeout: SETTLE_TIMEOUT_MS }).catch(() => undefined);
}

/** 页面或其中一块取数失败时的文字: 通用的「加载失败」提示框、各功能自己的「…加载失败」、整页兜底界面. */
const LOAD_FAILED = /加载失败|页面发生错误/;

export async function expectNoLoadFailure(page: Page): Promise<void> {
  await expect(page.locator("main").getByText(LOAD_FAILED), "页面显示加载失败").toHaveCount(0);
}

/**
 * 页面自己的内容已经出来且没有加载失败. 只看「正文有字」不够: 全局提醒横幅和「加载失败」提示框也是字.
 * 每个页面都有标题或页签; 再等接口都返回, 之后出不出「加载失败」才算定了.
 */
export async function expectPageLoaded(page: Page, issues: PageIssues, url: string): Promise<void> {
  const own = page.locator("main").locator("h1, h2, h3, h4, [role=tablist]");
  await expect(own.filter({ visible: true }).first(), `页面内容没出来: ${url}`).toBeVisible();
  await expect.poll(() => issues.pendingRequests(), `接口一直没返回: ${url}`).toEqual([]);
  await expectNoLoadFailure(page);
}

/** 片库列表视图里每一行的番号 (按页面上的先后). */
export async function shownNumbers(page: Page): Promise<string[]> {
  return await page.locator('main tbody a[href^="/meta/"] span').allInnerTexts();
}

async function usable(item: Locator): Promise<boolean> {
  return (await item.isVisible()) && (await item.isEnabled().catch(() => false));
}

async function labelOf(item: Locator): Promise<string> {
  const text = (await item.innerText({ timeout: ACTION_TIMEOUT_MS }).catch(() => "")).trim();
  if (text !== "") return text.split("\n")[0] ?? text;
  return (
    (await item.getAttribute("aria-label", { timeout: ACTION_TIMEOUT_MS }).catch(() => null)) ??
    "(无文字)"
  );
}

export interface SweepCount {
  tabs: number;
  segments: number;
  menus: number;
  selects: number;
  navs: number;
}

/**
 * 依次操作 `locator` 匹配到的每一个控件. 每次都按序号重新取: 点一个控件常会让别的控件重新渲染,
 * 事先取好的引用会失效. 看不见或不可用的跳过. 控件带去了别的页面 (如 RSS 的「阅读 / 订阅源」) 时先退回来再点下一个.
 */
async function eachControl(
  page: Page,
  issues: PageIssues,
  locator: Locator,
  kind: string,
  act: (item: Locator) => Promise<void>,
): Promise<number> {
  let done = 0;
  const home = new URL(page.url()).pathname;
  const total = await locator.count();
  for (let index = 0; index < total; index += 1) {
    const item = locator.nth(index);
    if (!(await usable(item))) continue;
    issues.during(`${kind}「${await labelOf(item)}」`);
    await act(item);
    await settle(page);
    await expectNoLoadFailure(page);
    if (new URL(page.url()).pathname !== home) {
      await page.goBack();
      await settle(page);
    }
    done += 1;
  }
  return done;
}

/**
 * 点遍页面上只切换视图、不改数据的控件: 页签、分段选项、下拉菜单 (只展开再关上, 不点菜单项)、下拉选择框
 * (同样只展开)、页内导航项 (不带 href 的 NavLink, 如设置页的分页). 改数据的按钮由 UAT 测试逐个有意地点, 这里不碰.
 *
 * 页签按文字去重, 点完一个再重新找没点过的: 页签下面还有页签时, 新出现的也会点到.
 */
export async function sweepViewControls(page: Page, issues: PageIssues): Promise<SweepCount> {
  const count: SweepCount = { tabs: 0, segments: 0, menus: 0, selects: 0, navs: 0 };
  // 设置页的分段选项是设置本身, 点了就有没保存的改动, 换分页时会问要不要离开: 这里一律离开, 不保存.
  const leave = page.getByRole("dialog").getByRole("button", { name: "离开, 不保存" });
  await page.addLocatorHandler(leave, async () => {
    await leave.click();
  });
  const home = new URL(page.url()).pathname;
  const seenTabs = new Set<string>();
  for (let round = 0; round < 60; round += 1) {
    const tabs = page.getByRole("tab", { selected: false });
    let next: Locator | undefined;
    let name = "";
    const total = await tabs.count();
    for (let index = 0; index < total && next === undefined; index += 1) {
      const tab = tabs.nth(index);
      const label = await labelOf(tab);
      if (seenTabs.has(label) || !(await usable(tab))) continue;
      seenTabs.add(label);
      next = tab;
      name = label;
      issues.during(`点页签「${label}」`);
    }
    if (next === undefined) break;
    await next.click({ timeout: ACTION_TIMEOUT_MS });
    await settle(page);
    await expectNoLoadFailure(page);
    count.tabs += 1;
    if (new URL(page.url()).pathname !== home) {
      // 有的页签是另一个地址 (如助理的「查询预设」), 那一页有它自己的测试: 看到打开了就退回来.
      // 换页时旧页面还会留一小会儿, 要等页签的选中状态变了才算换完.
      const tab = (selected: boolean) => page.getByRole("tab", { name, selected }).first();
      await tab(true).waitFor({ timeout: ACTION_TIMEOUT_MS });
      await page.goBack();
      await tab(false).waitFor({ timeout: ACTION_TIMEOUT_MS });
      await settle(page);
    }
  }

  count.segments = await eachControl(
    page,
    issues,
    page.locator(".mantine-SegmentedControl-label"),
    "点分段选项",
    async (item) => {
      await item.click({ timeout: ACTION_TIMEOUT_MS });
    },
  );

  count.menus = await eachControl(
    page,
    issues,
    page.locator('[aria-haspopup="menu"]'),
    "展开菜单",
    async (item) => {
      await item.click({ timeout: ACTION_TIMEOUT_MS });
      const menu = page.getByRole("menu").first();
      await menu.waitFor({ state: "visible", timeout: ACTION_TIMEOUT_MS });
      await page.keyboard.press("Escape");
      await menu.waitFor({ state: "hidden", timeout: ACTION_TIMEOUT_MS });
    },
  );

  count.selects = await eachControl(
    page,
    issues,
    page.locator('input[aria-haspopup="listbox"]'),
    "展开选择框",
    async (item) => {
      await item.click({ timeout: ACTION_TIMEOUT_MS });
      await page.keyboard.press("Escape");
    },
  );
  // 侧栏的入口是带 href 的链接, 不在这里; 不带 href 的 NavLink 只在页内切换分页.
  count.navs = await eachControl(
    page,
    issues,
    page.locator("main .mantine-NavLink-root:not([href])"),
    "点导航项",
    async (item) => {
      await item.click({ timeout: ACTION_TIMEOUT_MS });
    },
  );
  issues.during("点完");
  await page.removeLocatorHandler(leave);
  return count;
}
