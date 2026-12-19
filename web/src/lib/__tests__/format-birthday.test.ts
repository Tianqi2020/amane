import type { TFunction } from "i18next";
import { describe, expect, it } from "vitest";

import {
  ageAtRelease,
  ageFromBirthday,
  birthdayLabel,
  birthdayPrecision,
} from "../format-birthday";

const tr = ((key: string, o?: Record<string, unknown>) =>
  `${key}:${JSON.stringify(o ?? {})}`) as unknown as TFunction<"metadata">;
const asOf = new Date(2026, 11, 18);

describe("birthday precision", () => {
  it("reads precision from the 00 notation", () => {
    expect(birthdayPrecision("1993-11-30")).toBe("day");
    expect(birthdayPrecision("1993-11-00")).toBe("month");
    expect(birthdayPrecision("1993-00-00")).toBe("year");
    expect(birthdayPrecision("")).toBeNull();
    expect(birthdayPrecision(null)).toBeNull();
  });

  it("shows partial dates as year / year-month (never the -00 parts) with an approximate age", () => {
    const year = birthdayLabel("1993-00-00", tr, asOf) ?? "";
    expect(year).toContain("birthdayApproxAge");
    expect(year).toContain("birthdayYearOnly");
    expect(year).not.toContain("-00");
    const month = birthdayLabel("1993-11-00", tr, asOf) ?? "";
    expect(month).toContain("birthdayApproxAge");
    expect(month).toContain("birthdayYearMonth");
    expect(month).toMatch(/monthNumber\\?":11/);
    expect(month).not.toContain("-00");
    expect(birthdayLabel("1993-11-30", tr, asOf)).toContain("birthdayWithAge");
    expect(birthdayLabel(null, tr, asOf)).toBeNull();
  });

  it("uses the earliest possible day for age, and hides age at release when not exact", () => {
    expect(ageFromBirthday("1993-00-00", asOf)).toBe(33);
    // 1993-11-00: 已知区间里最早的一天是 1993-11-01, 到 2026-12-18 已满 33 岁; 1993-12-00 到 12-01 也已满
    expect(ageFromBirthday("1993-11-00", asOf)).toBe(33);
    expect(ageFromBirthday("1993-12-00", asOf)).toBe(33);
    expect(ageFromBirthday("1993-12-00", new Date(2026, 10, 30))).toBe(32);
    expect(ageFromBirthday("1993-00-00", new Date(2026, 0, 1))).toBe(33);
    expect(ageAtRelease("1993-00-00", "2015-06-01")).toBeNull();
    expect(ageAtRelease("1993-06-01", "2015-06-01")).toBe(22);
  });
});
