import { expect, test } from "./support/fixtures";
import { settle } from "./support/page";

/** UAT · 暂停处理: 详情页加标记、片库页标记与筛选、填依据后解除. 会改数据, 用自己的后端. */
test.use({ dataGroup: "uat-hold" });

test("加上暂停处理后片库页有标记、能筛出来, 解除必须填依据", async ({ page, manifest }) => {
  const movie = manifest.movies.find((item) => !item.discarded);
  if (movie === undefined) throw new Error("合成数据里没有未弃置的影片");
  const main = page.locator("main");
  const dialog = page.getByRole("dialog");

  await page.goto(`/meta/${movie.id}`);
  await settle(page);
  await main.getByRole("button", { name: "暂停处理", exact: true }).click();
  await dialog.getByLabel("说明").fill("等核实");
  await dialog.getByRole("button", { name: "暂停处理", exact: true }).click();
  const notice = main.getByRole("alert").filter({ hasText: "暂停处理" });
  await expect(notice).toContainText("年龄待核实");
  await expect(notice).toContainText("等核实");

  await page.goto("/meta");
  await settle(page);
  await main.getByRole("button", { name: "暂停处理", exact: true }).click();
  await settle(page);
  const card = main.getByRole("link").filter({ hasText: movie.number });
  await expect(card).toHaveCount(1);
  await expect(card).toContainText("暂停处理");
  const other = manifest.movies.find((item) => item.id !== movie.id && !item.discarded);
  if (other !== undefined)
    await expect(main.getByText(other.number, { exact: true })).toHaveCount(0);

  await page.goto(`/meta/${movie.id}`);
  await notice.getByRole("button", { name: "解除", exact: true }).click();
  const submit = dialog.getByRole("button", { name: "解除", exact: true });
  await expect(submit).toBeDisabled();
  await dialog.getByLabel("核实依据").fill("官方页面写明");
  await submit.click();
  await expect(notice).toHaveCount(0);
  await expect(main.getByRole("button", { name: "暂停处理", exact: true })).toBeVisible();
});
