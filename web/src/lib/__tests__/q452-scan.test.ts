// (fork) Q452 (G10c-14 / 27): 状态色经 lib/ui-colors, 不在组件里直写颜色名; 没有调用处的函数删掉.
import { describe, expect, it } from "vitest";

const sources = import.meta.glob<string>("../../{components,lib,routes}/**/*.{ts,tsx}", {
  query: "?raw",
  import: "default",
  eager: true,
});

const FILES = [
  "downloads/download-button",
  "forum/forum-card",
  "forum/forum-downloads-tab",
  "forum/forum-links-tab",
  "javlibrary-sync/diff-section",
  "javlibrary-sync/javlibrary-sync-card",
  "llm-service/llm-service-card",
  "llm-service/llm-service-detect",
  "llm-service/translation-service-banner",
  "provenance/affected-films-card",
  "schedule/schedules-page",
  "series/series-counts",
  "series/series-alert-badge",
  "series/series-poster-grid",
  "series/series-works-section",
  "site-cookie/site-cookie-panel",
  "undo/auto-reverts",
  "undo/undo-records-panel",
  "route-error",
  "library-shelf/favorite-toggle",
  "ui-features/feature-hidden-notice",
  "test-mode/test-mode-card",
];
const LITERAL = /(color|\bc)(=|: )\{?"(red|teal|green|blue|yellow|gray|orange)"/;

describe("颜色与死代码 (Q452)", () => {
  it("这些 fork 文件不直写状态色名", () => {
    const found = FILES.flatMap((name) => {
      const text = sources[`../../components/${name}.tsx`] ?? "";
      expect(text, name).not.toBe("");
      return text
        .split("\n")
        .filter((line) => LITERAL.test(line))
        .map((line) => `${name}: ${line.trim()}`);
    });
    expect(found).toEqual([]);
  });

  it("没有调用处的 findSettingsPage 已删", () => {
    const named = Object.values(sources).filter((text) => text.includes("findSettingsPage"));
    expect(named).toEqual([]);
  });
});
