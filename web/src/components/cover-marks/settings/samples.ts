// (fork) 设置页预览用的示例: 平常一部有哪些标记, 「实际大小」那一排各显示哪些.
import type { CoverMarkId, CoverSurface } from "@/lib/cover-marks/registry";

type Samples = { [S in CoverSurface]: readonly CoverMarkId<S>[] };

/** 平常一部. */
export const USUAL: Samples = {
  movie: ["censored", "score", "subtitle", "definition", "release"],
  actor: ["female", "films", "age"],
  work: ["missing", "edition", "download_links", "stills"],
  facet: ["favorite", "films"],
};

type Row = { [S in CoverSurface]: readonly (readonly CoverMarkId<S>[])[] };

export const WALL: Row = {
  movie: [
    ["censored", "score", "subtitle", "definition", "release"],
    ["uncensored", "vr", "my_score", "definition", "release"],
    ["censored", "leaked", "score", "subtitle", "release"],
    ["censored", "performer_flag", "held", "missing", "score", "definition", "release"],
  ],
  actor: [
    ["female", "films", "age"],
    ["female", "films"],
    ["male", "films", "overview_failed", "age"],
    ["female", "films", "age"],
  ],
  work: [
    ["owned", "stills"],
    ["missing", "edition", "download_links", "stills"],
    ["metadata_only", "held", "stills"],
    ["missing", "new", "download_pending", "stills"],
  ],
  facet: [["favorite", "films"], ["films"], ["films"], ["favorite", "films"]],
};
