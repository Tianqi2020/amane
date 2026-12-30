import path from "node:path";

import { test as base, expect, type Page, type Request } from "@playwright/test";

import { type Backend, startBackend } from "./backend";
import { loadManifest, type Manifest } from "./manifest";
import { expectNoLoadFailure } from "./page";

/**
 * 首次打开时的界面偏好; 已有就不动, 否则测不出「刷新后仍记得」.
 * 本地存储键来自 src/stores/ui.ts 与 src/i18n/index.ts.
 */
const INIT_SCRIPT = `
if (localStorage.getItem("amane-web") === null) {
  localStorage.setItem("amane-web", JSON.stringify({ state: { theme: "light", language: "zh-CN" }, version: 0 }));
  localStorage.setItem("amane-web-language", "zh-CN");
}
`;

/** 渲染崩溃时 src/components/error-boundary.tsx 显示的标题. */
const ERROR_BOUNDARY_TITLE = "页面发生错误";

interface AllowedHttp {
  status: number;
  path: RegExp;
}

/**
 * 一次测试里页面出的错: 未捕获异常、console.error、接口 4xx/5xx.
 * 测试结束时必须为空; 有意触发的先用 allowHttp / allowConsole 声明.
 */
export class PageIssues {
  private readonly issues: string[] = [];
  private readonly allowed: AllowedHttp[] = [];
  private readonly allowedConsole: RegExp[] = [];
  private readonly pending = new Set<Request>();
  private step = "打开页面";

  /** 记下接下来的操作, 之后出的错带上它, 失败信息里能看出是点了哪个控件. */
  during(step: string): void {
    this.step = step;
  }

  private push(issue: string): void {
    this.issues.push(`[${this.step}] ${issue}`);
  }

  allowHttp(status: number, pathPattern: RegExp): void {
    this.allowed.push({ status, path: pathPattern });
  }

  allowConsole(pattern: RegExp): void {
    this.allowedConsole.push(pattern);
  }

  /** 本测试是否声明过会有接口出错; 声明过的页面显示「加载失败」是应该的. */
  expectsHttpErrors(): boolean {
    return this.allowed.length > 0;
  }

  /** 发出去还没有结束的接口请求. */
  pendingRequests(): string[] {
    return [...this.pending].map((request) => new URL(request.url()).pathname);
  }

  attach(page: Page): void {
    page.on("request", (request) => {
      if (new URL(request.url()).pathname.startsWith("/api/")) this.pending.add(request);
    });
    page.on("requestfinished", (request) => this.pending.delete(request));
    page.on("requestfailed", (request) => this.pending.delete(request));
    page.on("pageerror", (error) => this.push(`未捕获异常: ${error.message}`));
    page.on("console", (message) => {
      if (message.type() !== "error") return;
      const text = message.text();
      // 资源加载失败另由下面的 response 监听按状态码判断 (含是否已声明预期).
      if (text.startsWith("Failed to load resource")) return;
      if (this.allowedConsole.some((pattern) => pattern.test(text))) return;
      this.push(`console.error: ${text}`);
    });
    page.on("response", (response) => {
      const url = new URL(response.url());
      if (!url.pathname.startsWith("/api/") || response.status() < 400) return;
      const status = response.status();
      if (this.allowed.some((rule) => rule.status === status && rule.path.test(url.pathname)))
        return;
      this.push(`接口 ${response.request().method()} ${url.pathname}${url.search} → ${status}`);
    });
  }

  list(): readonly string[] {
    return this.issues;
  }
}

interface WorkerFixtures {
  /**
   * 数据分组: 同组的测试可以共用一个后端, 不同组的一定不共用. 会改数据的测试文件用 `test.use` 给自己起一个组名,
   * 免得改动影响按合成数据算期望的测试; 只读的测试都留在默认组.
   */
  dataGroup: string;
  /** 后端不带合成数据 (见 startBackend); 用它时没有 manifest. */
  emptyData: boolean;
  backend: Backend;
  manifest: Manifest;
}

interface TestFixtures {
  issues: PageIssues;
}

function requiredEnv(name: string): string {
  const value = process.env[name];
  if (value === undefined || value === "")
    throw new Error(`缺少 ${name}: 测试须经 playwright.config.ts 的 globalSetup 启动`);
  return value;
}

export const test = base.extend<TestFixtures, WorkerFixtures>({
  dataGroup: ["readonly", { scope: "worker", option: true }],
  emptyData: [false, { scope: "worker", option: true }],
  backend: [
    async ({ emptyData }, use, workerInfo) => {
      const dataDir = path.join(requiredEnv("AMANE_E2E_ROOT"), `worker-${workerInfo.workerIndex}`);
      const backend = await startBackend(
        requiredEnv("AMANE_E2E_PYTHON"),
        requiredEnv("AMANE_E2E_TEMPLATE_DIR"),
        dataDir,
        emptyData,
      );
      await use(backend);
      await backend.stop();
    },
    { scope: "worker", timeout: 120_000 },
  ],
  manifest: [
    async ({ backend }, use) => {
      await use(loadManifest(backend.dataDir));
    },
    { scope: "worker" },
  ],
  baseURL: async ({ backend }, use) => {
    await use(backend.baseURL);
  },
  // Playwright 按参数的解构形状认依赖, 没有依赖时必须写空对象.
  // oxlint-disable-next-line no-empty-pattern
  issues: async ({}, use) => {
    await use(new PageIssues());
  },
  page: async ({ page, issues }, use) => {
    await page.addInitScript(INIT_SCRIPT);
    issues.attach(page);
    await use(page);
    if (!page.isClosed()) {
      await expect(page.getByText(ERROR_BOUNDARY_TITLE), "页面进入了错误兜底界面").toHaveCount(0);
      if (!issues.expectsHttpErrors()) await expectNoLoadFailure(page);
    }
    expect(issues.list(), "页面在测试过程中出错").toEqual([]);
  },
});

export { expect };
