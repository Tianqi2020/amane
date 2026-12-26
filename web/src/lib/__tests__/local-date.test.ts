// (fork) 列表里的「更新日期」按本地时区取, 不是截 UTC 原文.
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { localDate } from "@/lib/local-date";

beforeAll(() => {
  vi.stubEnv("TZ", "America/Halifax");
});
afterAll(() => {
  vi.unstubAllEnvs();
});

describe("localDate", () => {
  it("UTC 凌晨在本地还是前一天", () => {
    expect(localDate("2026-12-26T02:30:00Z")).toBe("2026-12-25");
    expect(localDate("2026-12-26T02:30:00+00:00")).toBe("2026-12-25");
    expect(localDate("2026-12-26T12:00:00Z")).toBe("2026-12-26");
  });

  it("不带时区的按 UTC 解释", () => {
    expect(localDate("2026-12-26T02:30:00.123456")).toBe("2026-12-25");
    expect(localDate("2026-12-26 02:30:00")).toBe("2026-12-25");
  });
});
