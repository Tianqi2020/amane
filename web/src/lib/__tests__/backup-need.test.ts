import { describe, expect, it } from "vitest";

import { needGigabytes } from "@/lib/backup-need";

describe("needGigabytes", () => {
  it.each([
    [20 * 1024 ** 3, "20.0"],
    [20.04 * 1024 ** 3, "20.1"],
    [1, "0.1"],
  ])("%d bytes -> %s", (bytes, expected) => {
    expect(needGigabytes(bytes)).toBe(expected);
  });
});
