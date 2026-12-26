import { describe, expect, it } from "vitest";
import { javlibraryFailureLabel } from "@/lib/javlibrary-failure";

// (fork) JavLibrary 的失败类别代号翻成界面说明.
const texts: Record<string, string> = {
  "tasks:result.javlibraryFailure.page_unrecognized": "检索页认不出",
  "tasks:result.javlibraryFailure.site_error": "错误码 {{code}}",
  "tasks:result.javlibrarySync.stopped.unreachable": "连不上",
};
const t = (key: string, options?: Record<string, unknown>) =>
  (texts[key] ?? String(options?.defaultValue ?? key)).replace("{{code}}", String(options?.code));

describe("javlibraryFailureLabel", () => {
  it.each([
    ["page_unrecognized", "检索页认不出"],
    ["site_error_-3", "错误码 -3"],
    ["unreachable", "连不上"],
    ["brand_new_code", "brand_new_code"],
    ["http_503", "http_503"],
  ])("%s", (category, label) => {
    expect(javlibraryFailureLabel(t, category)).toBe(label);
  });
});
