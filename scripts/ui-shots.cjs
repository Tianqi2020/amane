#!/usr/bin/env node
/**
 * 界面截图脚本 (fork 工具): 无头 Playwright Chromium, 宽 1440x900、窄 420x860 与中 1024x800, zh-CN.
 * 只放行 GET / HEAD 的 /api 请求, 其余一律拦成 403, 因此可安全连接真实后端.
 *
 * 用法:
 *   node scripts/ui-shots.cjs --base http://127.0.0.1:5173 --out <输出目录> [--pages pages.json] [--only a,b] [--viewports W,N]
 * 起开发服务器 (不要带 --open, 并设 BROWSER=none 防止在桌面开浏览器): BROWSER=none pnpm exec vite --port 5196 --strictPort
 * 依赖: 本机 playwright (require('playwright') 失败时读环境变量 PLAYWRIGHT_PATH, 指向 playwright 包目录).
 * 页面清单 JSON: [{ "name": "meta-list", "path": "/meta", "clicks": ["筛选"], "waitMs": 2800 }];
 *   clicks 按可见文本依次点击 (按钮/标签; "css=..." 前缀按 CSS 选择器点), 缺省为空. 视口 W=1440x900, N=420x860, M=1024x800. 默认清单见 DEFAULT_PAGES.
 */
const fs = require("node:fs");
const path = require("node:path");

const DEFAULT_PAGES = [
  { name: "home", path: "/" },
  { name: "meta-list", path: "/meta" },
  { name: "meta-detail", path: "/meta/1199" },
  { name: "actors-list", path: "/actors" },
  { name: "actor-detail", path: "/actors/38" },
  { name: "catalog", path: "/catalog" },
  { name: "catalog-tag", path: "/catalog/tag" },
  { name: "catalog-series", path: "/catalog/series" },
  { name: "catalog-user-tag", path: "/catalog/user_tag" },
  { name: "saved-queries", path: "/saved-queries" },
  { name: "feeds", path: "/feeds" },
  { name: "feed-sources", path: "/feeds/sources" },
  { name: "libraries", path: "/libraries" },
  { name: "library-detail", path: "/libraries/1" },
  { name: "plugins", path: "/plugins" },
  { name: "manual", path: "/manual" },
  { name: "tasks", path: "/tasks" },
  { name: "schedules", path: "/tasks?tab=schedules" },
  { name: "series-gaps", path: "/series-gaps" },
  { name: "series-gaps-subscriptions", path: "/series-gaps?tab=subscriptions" },
  { name: "series-gaps-new", path: "/series-gaps?tab=new" },
  { name: "nfo-reviews-nfo", path: "/nfo-reviews?tab=nfo" },
  { name: "nfo-reviews-series", path: "/nfo-reviews?tab=series" },
  { name: "nfo-reviews-duplicates", path: "/nfo-reviews?tab=duplicates" },
  { name: "nfo-reviews-identity", path: "/nfo-reviews?tab=identity" },
  { name: "nfo-reviews-facetDedup", path: "/nfo-reviews?tab=facetDedup" },
  { name: "nfo-reviews-costars", path: "/nfo-reviews?tab=costars" },
  { name: "nfo-reviews-unmask", path: "/nfo-reviews?tab=unmask" },
  { name: "nfo-reviews-unresolved", path: "/nfo-reviews?tab=unresolved" },
  { name: "nfo-reviews-images", path: "/nfo-reviews?tab=images" },
  { name: "nfo-reviews-placeholders", path: "/nfo-reviews?tab=placeholders" },
  { name: "nfo-reviews-outputs", path: "/nfo-reviews?tab=outputs" },
  { name: "javlibrary", path: "/feeds/sources?panel=javlibrary" },
  { name: "system", path: "/system" },
  { name: "logs", path: "/system?tab=logs" },
  { name: "data", path: "/data" },
  { name: "trash", path: "/data?tab=trash" },
  { name: "lineage", path: "/data?tab=lineage" },
  { name: "recompute", path: "/data?tab=recompute" },
];

const VIEWPORTS = {
  W: { width: 1440, height: 900 },
  N: { width: 420, height: 860 },
  M: { width: 1024, height: 800 },
};

function parseArgs(argv) {
  const o = {};
  for (let i = 2; i < argv.length; i += 2) {
    if (!argv[i].startsWith("--")) throw new Error(`bad arg ${argv[i]}`);
    o[argv[i].slice(2)] = argv[i + 1];
  }
  return o;
}

function loadPlaywright() {
  try {
    return require("playwright");
  } catch (e) {
    if (process.env.PLAYWRIGHT_PATH) return require(process.env.PLAYWRIGHT_PATH);
    throw e;
  }
}

async function main() {
  const args = parseArgs(process.argv);
  if (!args.base || !args.out) {
    console.error("需要 --base 与 --out");
    process.exit(2);
  }
  const pages = args.pages ? JSON.parse(fs.readFileSync(args.pages, "utf8")) : DEFAULT_PAGES;
  const only = args.only ? new Set(args.only.split(",")) : null;
  const vps = (args.viewports || "W,N").split(",");
  for (const vp of vps) {
    if (!VIEWPORTS[vp]) {
      console.error(`未知视口 ${vp}, 可用: ${Object.keys(VIEWPORTS).join(",")}`);
      process.exit(2);
    }
  }
  fs.mkdirSync(args.out, { recursive: true });

  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ headless: true });
  let blocked = 0;
  for (const vp of vps) {
    const ctx = await browser.newContext({ viewport: VIEWPORTS[vp], locale: "zh-CN" });
    await ctx.addInitScript(() => {
      localStorage.setItem("amane-web-language", "zh-CN");
      localStorage.removeItem("amane-web");
    });
    await ctx.route("**/api/**", (route) => {
      const m = route.request().method();
      if (m === "GET" || m === "HEAD") return route.continue();
      blocked++;
      return route.fulfill({ status: 403, body: "blocked by ui-shots" });
    });
    for (const p of pages) {
      if (only && !only.has(p.name)) continue;
      const page = await ctx.newPage();
      try {
        await page.goto(args.base + p.path, { waitUntil: "domcontentloaded" });
        await page.waitForTimeout(p.waitMs ?? 2800);
        for (const text of p.clicks ?? []) {
          // "css=选择器" 按 CSS 选择器点 (图标按钮、勾选框; 只用于只读的展开 / 勾选, 不要点提交类按钮); 其余按可见文本.
          const target = text.startsWith("css=")
            ? page.locator(text.slice(4)).first()
            : page.getByText(text, { exact: true }).first();
          await target.click({ timeout: 3000 });
          await page.waitForTimeout(800);
        }
        const h = await page.evaluate(() => document.documentElement.scrollHeight);
        await page.screenshot({
          path: path.join(args.out, `${vp}_${p.name}.png`),
          fullPage: h <= 5000,
        });
      } catch (e) {
        console.error(`FAIL ${vp}_${p.name}: ${e.message.split("\n")[0]}`);
      }
      await page.close();
    }
    await ctx.close();
  }
  await browser.close();
  console.log(`done, blocked non-GET api requests: ${blocked}`);
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
