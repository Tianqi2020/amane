import { defineConfig, devices } from "@playwright/test";

/**
 * (fork) 浏览器测试: 合成数据起的真后端 + 构建好的前端 (web/dist). 分层与判据见 docs/dev/testing.md「浏览器测试」.
 * 每路 (worker) 一个后端与一份数据目录, 见 e2e/support/fixtures.ts.
 */
export default defineConfig({
  testDir: "./e2e",
  globalSetup: "./e2e/support/global-setup.ts",
  fullyParallel: false,
  workers: Number(process.env.AMANE_E2E_WORKERS ?? "2"),
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  outputDir: "e2e-results",
  reporter: process.env.CI
    ? [["github"], ["list"], ["html", { open: "never", outputFolder: "e2e-report" }]]
    : [["list"]],
  use: {
    ...devices["Desktop Chrome"],
    viewport: { width: 1440, height: 900 },
    locale: "zh-CN",
    timezoneId: "UTC",
    trace: "off",
    screenshot: "only-on-failure",
    launchOptions: { executablePath: process.env.AMANE_E2E_CHROMIUM || undefined },
  },
});
