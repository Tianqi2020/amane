import { MantineProvider } from "@mantine/core";
import { render } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import { GenreCanonicalizeCounts } from "@/components/task/task-result-panel";
import i18n from "@/i18n";
import type { TaskResult } from "@/lib/task/display";

type GenreResult = Extract<TaskResult, { type: "genre_canonicalize" }>;

function labels(result: GenreResult): (string | null)[] {
  const { container } = render(<GenreCanonicalizeCounts result={result} />, {
    wrapper: MantineProvider,
  });
  return [...container.querySelectorAll(".mantine-Badge-label")].map((node) => node.textContent);
}

beforeAll(async () => {
  await i18n.changeLanguage("zh-CN");
});

describe("类别归一任务结果里的命中情况 (台账 Q104)", () => {
  it("有未命中率时按百分比列出, 连同各来源命中数", () => {
    const shown = labels({
      type: "genre_canonicalize",
      hit_table: 120,
      hit_seed: 30,
      hit_manual: 4,
      hit_llm: 5,
      hit_learned: 6,
      new_llm: 7,
      miss_rate: 0.0425,
    });
    expect(shown).toContain("未命中率 4.3%");
    expect(shown.filter((text) => /(^| )(120|30|4|5|6|7)$/.test(text ?? ""))).toHaveLength(6);
  });

  it("全部命中时写 0%, 不是不显示", () => {
    expect(labels({ type: "genre_canonicalize", miss_rate: 0 })).toContain("未命中率 0%");
  });

  it("以前的任务结果没有这一项, 不显示", () => {
    const shown = labels({ type: "genre_canonicalize" }).join(" ");
    expect(shown).not.toContain("未命中率");
    expect(shown).not.toContain("命中");
  });
});
