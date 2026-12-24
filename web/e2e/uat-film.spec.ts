import type { Page } from "@playwright/test";

import { expect, test } from "./support/fixtures";
import { movie } from "./support/manifest";

/** UAT · 影片详情: 三个页签、「更多」菜单、预告片开场静音; 任务页的 115 一栏. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-film" });

const NUMBER = "ABC-005";
const tab = (page: Page, name: string) => page.locator("main").getByRole("tab", { name });
const param = (page: Page, name: string) => new URL(page.url()).searchParams.get(name);

test("页签写进地址: 刷新还在, 地址带着就直接打开那一个, 写错的回到第一个", async ({
  page,
  manifest,
}) => {
  const url = `/meta/${movie(manifest, NUMBER).id}`;
  await page.goto(url);
  await expect(tab(page, "播放与评论")).toHaveAttribute("aria-selected", "true");
  await tab(page, "文件与 115").click();
  await expect.poll(() => param(page, "tab")).toBe("files");
  await page.reload();
  await expect(tab(page, "文件与 115")).toHaveAttribute("aria-selected", "true");
  await page.goto(`${url}?tab=records`);
  await expect(tab(page, "来源与记录")).toHaveAttribute("aria-selected", "true");
  await page.goto(`${url}?tab=nope`);
  await expect(tab(page, "播放与评论")).toHaveAttribute("aria-selected", "true");
});

test("更多: 锁定一项字段后刷新还锁着, 再点解开; 弃置打开的是弃置弹窗", async ({
  page,
  manifest,
}) => {
  await page.goto(`/meta/${movie(manifest, NUMBER).id}`);
  const more = page.locator("main").getByRole("button", { name: "更多", exact: true });
  const locks = page.getByRole("menuitem", { name: "标题", exact: true });
  const openLocks = async () => {
    await more.click();
    await page.getByRole("menuitem", { name: "字段锁定" }).hover();
    await expect(locks).toBeVisible();
  };
  for (const locked of [true, false]) {
    await openLocks();
    const saved = page.waitForResponse((r) => r.request().method() !== "GET");
    await locks.click();
    expect((await saved).status()).toBe(200);
    await page.reload();
    await openLocks();
    await expect(locks.locator(".tabler-icon-check")).toHaveCount(locked ? 1 : 0);
    await page.reload();
  }

  await more.click();
  await page.getByRole("menuitem", { name: "弃置", exact: true }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("dialog").getByRole("button", { name: "取消" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("预告片默认静音开场, 能手动打开声音; 设置里关掉后有声开场", async ({ page, manifest }) => {
  const { id } = movie(manifest, NUMBER);
  // 合成数据没有预告片: 给接口的回答补一个地址. 视频请求不回应, 播放器停在加载中.
  await page.route(`**/api/metadata/${id}`, async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      json: { ...(await response.json()), trailer_local_url: "/e2e-trailer.mp4" },
    });
  });
  await page.route("**/e2e-trailer.mp4", () => undefined);
  const video = page.locator("main video");
  const volume = () => video.evaluate((el: HTMLVideoElement) => (el.muted ? 0 : el.volume));
  const play = async () => {
    await page.goto(`/meta/${id}`);
    await page.getByRole("button", { name: "播放预告片" }).first().click();
    await expect(video).toBeAttached();
  };

  await play();
  await expect.poll(volume).toBe(0);
  await video.hover();
  await page.getByRole("button", { name: "恢复音量" }).click();
  await expect.poll(volume).toBe(1);
  await play();
  await expect.poll(volume, "上次打开过声音, 下一次仍从静音开始").toBe(0);

  await page.goto("/settings?section=ui");
  await page.getByRole("switch", { name: "预告片默认静音" }).click({ force: true });
  await page.getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.getByText("有未保存的更改", { exact: true })).toBeHidden();
  await play();
  await expect.poll(volume).toBe(1);
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

test("任务页: 115 有问题的在顶上报数字, 点过去是重新打包那一页", async ({ page }) => {
  await page.goto("/tasks");
  const summary = page.getByTestId("tasks-cloud115");
  await expect(summary).toContainText("后台重新打包");
  await expect(summary, "没有要传的就不报传输").not.toContainText("传输");
  await summary.getByRole("link").click();
  await expect(page).toHaveURL(/\/cloud115\?.*tab=originals/);
  await expect(page.getByRole("tab", { name: "传输与打包" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
});
