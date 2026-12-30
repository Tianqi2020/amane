import { test } from "./support/fixtures";
import { expectPageLoaded, settle, sweepViewControls } from "./support/page";
import { PAGE_URLS } from "./support/routes";

/** 刚装好、一部影片都没有: 每个不指向具体条目的页面都能打开、能切换视图, 不报错也不空白. */
test.use({ dataGroup: "empty", emptyData: true });
test.describe.configure({ mode: "parallel" });

const URLS = Object.entries(PAGE_URLS)
  .filter(([pattern]) => !pattern.includes("$") || pattern === "/catalog/$kind")
  .flatMap(([, urls]) => urls);

for (const url of URLS) {
  test(`空库打开 ${url}`, async ({ page, issues }) => {
    await page.goto(url);
    await settle(page);
    await expectPageLoaded(page, issues, url);
    await sweepViewControls(page, issues);
  });
}
