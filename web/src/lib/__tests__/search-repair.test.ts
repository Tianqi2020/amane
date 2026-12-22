import { describe, expect, it } from "vitest";

import { invalidSearchKeys, repairSearch } from "@/lib/search-repair";

describe("invalidSearchKeys", () => {
  it.each([
    [
      "逐参数的错误去重",
      { issues: [{ path: ["a"] }, { path: ["b", 0] }, { path: ["a"] }] },
      ["a", "b"],
    ],
    ["标准写法 {key}", { issues: [{ path: [{ key: "a" }] }] }, ["a"]],
    ["没有指明参数", { issues: [{ path: [] }, {}] }, []],
    ["参数名不是字符串", { issues: [{ path: [0] }] }, []],
    ["不是校验结果", new Error("x"), []],
    ["没有原因", undefined, []],
  ])("%s", (_name, cause, expected) => {
    expect(invalidSearchKeys(cause)).toEqual(expected);
  });
});

describe("repairSearch", () => {
  it.each([
    [
      "字符串不合法: 只丢这一个",
      { sort_by: "nope", q: "x" },
      ["sort_by"],
      { search: { q: "x" }, dropped: ["sort_by"] },
    ],
    [
      "布尔与数值先改写成字符串",
      { has_files: true, vr: 1 },
      ["has_files", "vr"],
      { search: { has_files: "true", vr: "1" }, dropped: [] },
    ],
    ["数组与对象直接丢", { ids: [1], o: {} }, ["ids", "o"], { search: {}, dropped: ["ids", "o"] }],
    ["说不清是哪个参数: 全部丢", { a: 1, b: "x" }, [], { search: {}, dropped: ["a", "b"] }],
    ["出错的参数不在网址里: 全部丢", { a: 1 }, ["q"], { search: {}, dropped: ["a"] }],
    ["已经没有参数: 修不了", {}, ["q"], null],
  ])("%s", (_name, search, keys, expected) => {
    expect(repairSearch(search, keys)).toEqual(expected);
  });

  it("反复修复必然收敛", () => {
    let search: Record<string, unknown> = { a: true, b: 3, c: "x" };
    let rounds = 0;
    for (;;) {
      const repair = repairSearch(search, ["a", "b", "c"]);
      if (repair === null) break;
      search = repair.search;
      rounds += 1;
      expect(rounds).toBeLessThan(5);
    }
    expect(search).toEqual({});
  });
});
