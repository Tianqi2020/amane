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

  it("shows 00 notation and an approximate age for partial dates", () => {
    expect(birthdayLabel("1993-00-00", tr, asOf)).toContain("birthdayApproxAge");
    expect(birthdayLabel("1993-00-00", tr, asOf)).toContain("1993-00-00");
    expect(birthdayLabel("1993-11-00", tr, asOf)).toContain("birthdayApproxAge");
    expect(birthdayLabel("1993-11-30", tr, asOf)).toContain("birthdayWithAge");
    expect(birthdayLabel(null, tr, asOf)).toBeNull();
  });

  it("uses the earliest possible day for age, and hides age at release when not exact", () => {
    expect(ageFromBirthday("1993-00-00", asOf)).toBe(33);
    expect(ageAtRelease("1993-00-00", "2015-06-01")).toBeNull();
    expect(ageAtRelease("1993-06-01", "2015-06-01")).toBe(22);
  });
});
