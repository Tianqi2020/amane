import { describe, expect, it } from "vitest";
import { isSafeOrigin, originSearchParam } from "@/lib/origin";

describe("isSafeOrigin", () => {
  it.each(["/nfo-reviews?tab=series&page=2", "/", "/series-gaps/12?tab=new"])(
    "放行站内地址 %s",
    (v) => {
      expect(isSafeOrigin(v)).toBe(true);
    },
  );
  it.each(["//evil.example", "/\\evil.example", "https://evil.example", "meta/1", ""])(
    "拒绝 %s",
    (v) => {
      expect(isSafeOrigin(v)).toBe(false);
    },
  );
});

describe("originSearchParam", () => {
  it("合规地址原样保留, 不合规或非字符串按未提供处理", () => {
    expect(originSearchParam.parse("/tasks?page=3")).toBe("/tasks?page=3");
    expect(originSearchParam.parse("//evil.example")).toBeUndefined();
    expect(originSearchParam.parse(42)).toBeUndefined();
    expect(originSearchParam.parse(undefined)).toBeUndefined();
  });
});
