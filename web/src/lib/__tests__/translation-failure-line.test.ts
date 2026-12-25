import { describe, expect, it } from "vitest";
import i18n from "@/i18n";
import { translationFailureLine } from "@/lib/translation-failure-line";

// (fork) 审计翻译组 4、5: 任务失败明细显示说明, 不显示英文代号.
describe.each([
  ["zh-CN", "架空: 模型输出不可用 (空、与原文相同或仍是原文语言)", "名: 没有译文"],
  ["en", "架空: ", "名: "],
])("translationFailureLine %s", (lang, invalid, empty) => {
  it("代号换成当前语言的说明", async () => {
    await i18n.changeLanguage(lang);
    const t = i18n.getFixedT(lang, ["tasks", "metadata"]) as unknown as (key: string) => string;
    for (const line of ["架空: invalid_output", "名: empty", "名: timeout", "名: refusal"]) {
      expect(translationFailureLine(t, line)).not.toBe(line);
    }
    expect(translationFailureLine(t, "架空: invalid_output")).toContain(invalid);
    expect(translationFailureLine(t, "名: empty")).toContain(empty);
    expect(translationFailureLine(t, "A: B: timeout").startsWith("A: B: ")).toBe(true);
  });

  it("中文说明与不认识的原样显示", () => {
    const t = i18n.getFixedT(lang, ["tasks", "metadata"]) as unknown as (key: string) => string;
    expect(translationFailureLine(t, "12: 翻译器不可用")).toBe("12: 翻译器不可用");
    expect(translationFailureLine(t, "翻译器不可用")).toBe("翻译器不可用");
  });
});
