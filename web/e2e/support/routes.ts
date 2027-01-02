import { readdirSync } from "node:fs";
import path from "node:path";

import { REPO_ROOT } from "./backend";
import { type FacetKind, facetId, libraryId, type Manifest, movie } from "./manifest";

const ROUTES_DIR = path.join(REPO_ROOT, "web", "src", "routes");

/**
 * 从 src/routes/ 的文件名推出页面路径 (TanStack Router 的平铺命名): `.` 分段, `index` 是父路径本身,
 * 段尾 `_` 表示不嵌在同名布局里. 有子路由的文件是布局, 自己不是一个页面.
 */
export function routePatterns(): string[] {
  const names = readdirSync(ROUTES_DIR)
    .filter((file) => file.endsWith(".tsx") && file !== "__root.tsx")
    .map((file) => file.slice(0, -".tsx".length));
  const isLayout = (name: string) => names.some((other) => other.startsWith(`${name}.`));
  return names
    .filter((name) => !isLayout(name))
    .map((name) => {
      const segments = name
        .split(".")
        .filter((segment) => segment !== "index")
        .map((segment) => segment.replace(/_$/, ""));
      return `/${segments.join("/")}`;
    })
    .toSorted();
}

/**
 * 每个页面在合成数据上实际打开的地址. 新增页面而这里没登记时, 冒烟测试直接失败并指出缺哪一个:
 * 带参数的页面选一两个有代表性的条目, 写成 `{种类:名字}` 占位, 运行时按合成数据的期望清单换成 id
 * (测试标题在收集阶段就要确定, 那时还没有生成合成数据).
 */
export const PAGE_URLS: Record<string, string[]> = {
  "/": ["/"],
  "/actors": ["/actors"],
  "/actors/$actorId": ["/actors/{actor:演员 A}"],
  "/catalog": ["/catalog"],
  // 演员不在分类页里 (CATALOG_FACET_KINDS), 它的列表页是 "/actors".
  "/catalog/$kind": ["director", "tag", "studio", "publisher", "series", "user_tag"].map(
    (kind) => `/catalog/${kind}`,
  ),
  "/catalog/$kind/$facetId": [
    "/catalog/studio/{studio:制作商 1}",
    "/catalog/series/{series:系列 1}",
    "/catalog/tag/{tag:标签 1}",
  ],
  "/client": ["/client"],
  "/cloud115": ["", "?tab=plan", "?tab=originals", "?tab=transfers", "?tab=files"].map(
    (search) => `/cloud115${search}`,
  ),
  "/transcode": ["/transcode", "/transcode?tab=originals", "/transcode?tab=replace"],
  "/data": [
    "/data",
    "/data?tab=trash",
    "/data?tab=lineage",
    "/data?tab=recompute",
    "/data?tab=logs",
    "/data?tab=history",
    "/data?tab=history&view=cast", // (fork, Q336) 演员表改动视图
  ],
  "/feeds": ["/feeds"],
  "/feeds/sources": ["/feeds/sources", "/feeds/sources?panel=javlibrary"],
  "/forum-links": ["/forum-links"],
  "/libraries": ["/libraries"],
  "/libraries/$libraryId": ["/libraries/{library:媒体库 1}", "/libraries/{library:媒体库 2}"],
  // 只剩跳转的地址留空, 跳转由 uat-shell.spec.ts 按 src/lib/moved-pages.ts 逐条打开.
  "/logs": [],
  "/manual": ["/manual"],
  "/meta": ["/meta", "/meta?view=list", "/meta?tab=series"],
  "/meta/$metadataId": [
    "/meta/{movie:ABC-005}",
    "/meta/{movie:ABC-005}?tab=files",
    "/meta/{movie:ABC-005}?tab=records",
    "/meta/{movie:ABC-014}",
    "/meta/{movie:XYZ-006}",
  ],
  "/network": [],
  "/nfo-reviews": ["/nfo-reviews"],
  "/plugins": [],
  "/saved-queries": ["/saved-queries"],
  "/saved-queries/$queryId": ["/saved-queries/1"],
  "/schedules": [],
  "/series-gaps": ["/series-gaps"],
  "/series-gaps/$facetId": ["/series-gaps/{series:系列 1}"],
  "/series-gaps/catalog/$catalogId": ["/series-gaps/catalog/{catalog:系列 1}"],
  "/settings": ["", "?section=network", "?section=plugins", "?q=%E5%AF%86%E9%92%A5"].map(
    (search) => `/settings${search}`,
  ),
  "/system": [],
  "/tasks": ["/tasks", "/tasks?tab=schedules"],
};

const FACET_KINDS: readonly FacetKind[] = [
  "studio",
  "publisher",
  "series",
  "tag",
  "director",
  "actor",
];

function isFacetKind(kind: string): kind is FacetKind {
  return FACET_KINDS.some((k) => k === kind);
}

/** 把 `{种类:名字}` 换成合成数据里的 id. */
export function resolveUrl(template: string, manifest: Manifest): string {
  return template.replace(/\{(\w+):([^}]+)\}/g, (_match, kind: string, name: string) => {
    if (kind === "movie") return String(movie(manifest, name).id);
    if (kind === "library") return String(libraryId(manifest, name));
    if (kind === "catalog") {
      const id = manifest.series_catalogs[name];
      if (id === undefined) throw new Error(`合成数据里没有系列清单「${name}」`);
      return String(id);
    }
    if (isFacetKind(kind)) return String(facetId(manifest, kind, name));
    throw new Error(`地址占位的种类不认识: ${kind}`);
  });
}
