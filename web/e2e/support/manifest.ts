import { readFileSync } from "node:fs";
import path from "node:path";

/** 与 `scripts/e2e/seed.py::_manifest` 的输出同形. */
export interface SeedMovie {
  id: number;
  number: string;
  title: string;
  release: string;
  runtime: number;
  score: number;
  studio: string;
  publisher: string;
  series: string | null;
  directors: string[];
  actors: string[];
  tags: string[];
  vr: boolean;
  library_ids: number[];
  favorite: boolean;
  discarded: boolean;
  /** 合集识别的结果; 不是合集为空. */
  compilation: { kind: string; presence: string; level: string } | null;
}

export interface SeedActor {
  name: string;
  gender: string;
  favorite: boolean;
}

export type FacetKind = "studio" | "publisher" | "series" | "tag" | "director" | "actor";

export interface Manifest {
  movies: SeedMovie[];
  /** 大片库另加的影片 (AMANE_E2E_BULK), 不设时为空; 不在 `movies` 里. */
  bulk: SeedMovie[];
  actors: SeedActor[];
  favorite_series: string[];
  facets: Record<FacetKind, Record<string, number>>;
  libraries: Record<string, number>;
  series_catalogs: Record<string, number>;
  /** 待处理分页 → 该页待处理的番号. */
  reviews: Record<string, string>;
  /** 分类重名待审的一组写法. */
  dedup_names: string[];
  forum: { number: string; tracked: string };
  /** 115 核实表里的几份: 待处理、有问题的番号, 认不出番号的文件名. */
  cloud115: { pending: string; problem: string; unnamed: string };
  /** 转码的几件: 可以替换的、换好了还没传的、有问题的、省得太少的、排队中的; 取回文件夹里没转过的. */
  transcode: Record<"ready" | "unsent" | "problem" | "skipped" | "pending" | "original", string>;
}

export function loadManifest(dataDir: string): Manifest {
  const parsed: unknown = JSON.parse(readFileSync(path.join(dataDir, "manifest.json"), "utf8"));
  if (typeof parsed !== "object" || parsed === null || !("movies" in parsed)) {
    throw new Error("manifest.json 形状不对, 先重新生成合成数据");
  }
  // 文件由同仓库的 seed.py 写出, 形状由上面的接口与 seed.py 共同约定.
  return parsed as Manifest;
}

/** 按名字取分类 id; 名字不在合成数据里直接报错, 免得测试静默地拿 undefined 拼地址. */
export function facetId(manifest: Manifest, kind: FacetKind, name: string): number {
  const id = manifest.facets[kind][name];
  if (id === undefined) throw new Error(`合成数据里没有${kind}「${name}」`);
  return id;
}

export function libraryId(manifest: Manifest, name: string): number {
  const id = manifest.libraries[name];
  if (id === undefined) throw new Error(`合成数据里没有媒体库「${name}」`);
  return id;
}

export function movie(manifest: Manifest, number: string): SeedMovie {
  const found = manifest.movies.find((m) => m.number === number);
  if (found === undefined) throw new Error(`合成数据里没有番号 ${number}`);
  return found;
}

/** 片库不加筛选、不搜索时列出的影片: 弃置的不在里面 (搜索或选「已弃置」才列出). */
export function shelfMovies(manifest: Manifest): SeedMovie[] {
  return manifest.movies.filter((m) => !m.discarded);
}

/** 片库列表视图默认的每页部数 (src/lib/page-size.ts 的 metaList). */
export const LIST_PAGE_SIZE = 50;

/** 片库列表视图不加筛选时第一页的行数, 含大片库另加的影片. */
export function shelfPageLength(manifest: Manifest): number {
  return Math.min(shelfMovies(manifest).length + manifest.bulk.length, LIST_PAGE_SIZE);
}

/** 一个系列里的全部番号. */
export function seriesNumbers(manifest: Manifest, name: string): string[] {
  return manifest.movies.filter((m) => m.series === name).map((m) => m.number);
}
