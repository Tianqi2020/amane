import { MantineProvider } from "@mantine/core";
import { render } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import type { MetadataListItem } from "@/client/types.gen";
import { CompletenessBadge } from "@/components/media/completeness-badge";
import i18n from "@/i18n";

type Marks = Pick<MetadataListItem, "missing" | "missing_source_none" | "actors_unknown">;

/** 标记的文字; 没有标记返回 null. */
function badgeLabel(marks: Marks): string | null {
  const { container } = render(<CompletenessBadge marks={marks} />, { wrapper: MantineProvider });
  return container.querySelector(".mantine-Badge-label")?.textContent ?? null;
}

beforeAll(async () => {
  await i18n.changeLanguage("zh-CN");
});

describe("片库卡片的完整度标记", () => {
  it.each<[string, Marks, string | null]>([
    ["不缺", { missing: [], missing_source_none: [] }, null],
    ["没给字段", {}, null],
    ["都还可能补上", { missing: ["plot", "actors"], missing_source_none: [] }, "缺 2 项"],
    [
      "暂时找不到的不计数",
      { missing: ["plot", "actors"], missing_source_none: ["actors"] },
      "缺 1 项",
    ],
    ["全是暂时找不到", { missing: ["actors"], missing_source_none: ["actors"] }, "暂时找不到"],
  ])("%s", (_name, marks, expected) => {
    expect(badgeLabel(marks)).toBe(expected);
  });
});
