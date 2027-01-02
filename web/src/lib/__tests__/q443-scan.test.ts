// (fork) Q443 (G10a-26 / 27 / 29): 对 oxlint 不起作用的忽略注释、多余的断言、弃置原因表单的两份实现.
import { describe, expect, it } from "vitest";

const sources = import.meta.glob<string>("../../{components,routes,lib,hooks}/**/*.{ts,tsx}", {
  query: "?raw",
  import: "default",
  eager: true,
});

const holders = (pattern: RegExp) =>
  Object.entries(sources)
    .filter(([path, text]) => !path.includes("__tests__") && pattern.test(text))
    .map(([path]) => path.split("/").at(-1));

describe("界面代码规范 (Q443)", () => {
  it("忽略注释用 oxlint 认得的写法", () => {
    expect(holders(/biome-ignore/)).toEqual([]);
  });

  it("类型已经够用的地方不写断言", () => {
    expect(holders(/JSON\.parse\(item\.stale_fields \?\? "\[\]"\) as /)).toEqual([]);
    expect(
      holders(/common_numbers as string|\.sites as string\[\]|item=\{item as Evidence\}/),
    ).toEqual([]);
  });

  it("弃置原因表单只有一份", () => {
    expect(holders(/<TagsInput\s+label=\{t\("discard\.customReasons"\)\}/)).toEqual([
      "discard-reason-fields.tsx",
    ]);
  });
});
