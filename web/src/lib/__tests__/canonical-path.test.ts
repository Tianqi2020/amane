import { describe, expect, it } from "vitest";

import { canonicalAncestor, splitCanonicalPath } from "@/lib/canonical-path";

describe("canonicalAncestor", () => {
  it.each([
    ["//server/share/a/b", 1, "//server/share/a"],
    ["//server/share/a/b", 0, "//server/share"],
    ["S:/movies/a", 1, "S:/movies"],
    ["/data/movies", 1, "/data"],
    ["a/b/c", 2, "a/b"],
  ])("%s level %i -> %s", (path, index, expected) => {
    expect(canonicalAncestor(splitCanonicalPath(path), index)).toBe(expected);
  });
});
