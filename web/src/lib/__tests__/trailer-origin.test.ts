// (fork) 预告片出处的识别.
import { describe, expect, it } from "vitest";
import { trailerOrigin } from "@/lib/media/trailer-origin";

describe("trailerOrigin", () => {
  it("网页存档 (带低清档位)、javdb、其它", () => {
    const archived = "https://web.archive.org/web/id_/https://cc3001.dmm.co.jp/x/abc00001_dm_w.mp4";
    expect(trailerOrigin(archived)).toEqual({ kind: "archive", lines: 360 });
    expect(trailerOrigin(archived.replace("_dm_w", "_mhb_w"))).toEqual({
      kind: "archive",
      lines: null,
    });
    expect(trailerOrigin("https://c0.jdbstatic.com/a.mp4")).toEqual({ kind: "javdb" });
    expect(trailerOrigin("https://cc3001.dmm.co.jp/a.mp4")).toBeNull();
    expect(trailerOrigin(null)).toBeNull();
  });
});
