import { describe, expect, it } from "vitest";
import { extractClearConfirm, extractErrorMessage } from "@/lib/api-error";

// (fork) 保存会清空已保存的凭据 / 站点出口时后端回 409 (`config/clear_guard.py`), 设置页据此弹窗确认.
describe("extractClearConfirm", () => {
  it.each([
    [
      "409 confirm_clear",
      { detail: { code: "confirm_clear", paths: ["a.b", 3, "c"], message: "m" } },
      ["a.b", "c"],
    ],
    ["别的 code", { detail: { code: "other", paths: ["a"] } }, []],
    ["paths 不是数组", { detail: { code: "confirm_clear", paths: "a" } }, []],
    ["字符串 detail", { detail: "失败" }, []],
    ["不是对象", "boom", []],
    ["null", null, []],
  ])("%s", (_name, error, expected) => {
    expect(extractClearConfirm(error)).toEqual(expected);
  });
});

describe("extractErrorMessage", () => {
  it("结构化 detail 用它自带的说明", () => {
    expect(extractErrorMessage({ detail: { code: "confirm_clear", message: "要确认" } }, "x")).toBe(
      "要确认",
    );
  });
  it("结构化 detail 没有说明时退回默认", () => {
    expect(extractErrorMessage({ detail: { code: "confirm_clear" } }, "默认")).toBe("默认");
  });
});
