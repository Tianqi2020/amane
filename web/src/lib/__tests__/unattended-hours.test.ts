// (fork) 英文的时长选项曾把键名当成文案写进语言文件, 界面显示键名.
import { describe, expect, it } from "vitest";
import i18n from "@/i18n";

describe("无人模式时长选项", () => {
  it("英文按单复数显示小时数", async () => {
    await i18n.changeLanguage("en");
    expect(i18n.t("common:unattended.hours", { count: 1 })).toBe("1 hour");
    expect(i18n.t("common:unattended.hours", { count: 8 })).toBe("8 hours");
  });
});
