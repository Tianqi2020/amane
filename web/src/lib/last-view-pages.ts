/**
 * (fork) 记住「上次的选择」的登记表: 哪些页面记, 每个地址参数算哪一类. 存取与恢复见 `lib/last-view.ts`.
 *
 * 口径:
 * - 页签各有自己地址的页面另记「上次在哪个页签」, 见 `SECTION_PAGES`.
 * - `look` / `sort` 显示方式与排序: 所有页面都记.
 * - `filter` / `tab` 筛选与页签: 浏览类页面都记, 页面上看得见、能一键清除.
 *   待办与进度类页面 (待处理、任务、系统、数据、设置) 不记, 每次从默认开始, 免得漏看事项.
 * - `once` 搜索词、页码、定位参数: 刷新后还在, 下次进入时清空.
 * - `pass` 与列表内容无关 (返回链接用的来处).
 *
 * 路由新增地址参数而没有登记时, `last-view.test.tsx` 报错.
 */
export type ParamKind = "look" | "sort" | "filter" | "tab" | "once" | "pass";

export interface PageRule {
  params: Readonly<Record<string, ParamKind>>;
  /** 各页签的筛选与排序各记各的: 页签参数名与缺省页签. */
  perTab?: { param: string; fallback: string };
  /** 同一模板的各个地址 (各分类、各媒体库) 共用显示方式与排序; 筛选仍各记各的. */
  sharedLook?: true;
}

export const REMEMBERED_PAGES: Readonly<Record<string, PageRule>> = {
  "/meta": {
    params: {
      view: "look",
      sort_by: "sort",
      order: "sort",
      series_sort: "sort",
      series_order: "sort",
      tab: "tab",
      favorite: "filter",
      wanted: "filter",
      actor_id: "filter",
      director_id: "filter",
      tag_id: "filter",
      studio_id: "filter",
      publisher_id: "filter",
      series_id: "filter",
      user_tag_id: "filter",
      library_id: "filter",
      match_any: "filter",
      has_files: "filter",
      has_subtitle: "filter",
      vr: "filter",
      discarded: "filter",
      uncensored: "filter",
      mosaic: "filter",
      definition: "filter",
      content_type: "filter",
      missing: "filter",
      missing_required: "filter",
      required_source_none: "filter",
      missing_unscraped: "filter",
      performer_flag: "filter",
      performer_category: "filter",
      compilation_kind: "filter",
      compilation_presence: "filter",
      compilation_level: "filter",
      compilation_overlap: "filter",
      compilation_form: "filter",
      plot_translation: "filter",
      q: "once",
      semantic: "once",
      kind: "once",
      seed: "once",
      page: "once",
      saved_query_id: "once",
    },
  },
  "/actors": {
    params: {
      view: "look",
      sort_by: "sort",
      order: "sort",
      favorite: "filter",
      gender: "filter",
      unknown_gender: "filter",
      no_info: "filter",
      no_image: "filter",
      filmless: "filter",
      has_person: "filter",
      has_image: "filter",
      include_filmless: "filter",
      user_tag_id: "filter",
      user_tag_match: "filter",
      birthday_min: "filter",
      birthday_max: "filter",
      height_min: "filter",
      height_max: "filter",
      bust_min: "filter",
      bust_max: "filter",
      waist_min: "filter",
      waist_max: "filter",
      hip_min: "filter",
      hip_max: "filter",
      cup_min: "filter",
      cup_max: "filter",
      birthplace: "filter",
      overview_translation: "filter",
      q: "once",
      page: "once",
      saved_query_id: "once",
    },
  },
  "/catalog/$kind": {
    sharedLook: true,
    params: {
      view: "look",
      sort_by: "sort",
      order: "sort",
      favorite: "filter",
      q: "once",
      page: "once",
    },
  },
  "/saved-queries": { params: { entity: "filter", q: "once" } },
  "/saved-queries/$queryId": { params: { sort: "sort", order: "sort", page: "once" } },
  "/series-gaps": {
    perTab: { param: "tab", fallback: "overview" },
    params: {
      tab: "tab",
      sort: "sort",
      order: "sort",
      kinds: "filter",
      gap: "filter",
      sub: "filter",
      new: "filter",
      err: "filter",
      q: "once",
      page: "once",
    },
  },
  "/forum-links": {
    perTab: { param: "tab", fallback: "links" },
    params: {
      tab: "tab",
      sort: "sort",
      order: "sort",
      sources: "filter",
      number: "once",
      page: "once",
    },
  },
  "/feeds": {
    params: {
      state: "filter",
      read: "filter",
      feed: "once",
      group: "once",
      q: "once",
      page: "once",
      nodedupe: "filter",
    },
  },
  "/feeds/sources": {
    params: {
      sort_by: "sort",
      order: "sort",
      enabled: "filter",
      auto_enqueue: "filter",
      feed: "once",
      q: "once",
      page: "once",
    },
  },
  "/libraries/$libraryId": {
    sharedLook: true,
    params: {
      sort_by: "sort",
      order: "sort",
      status: "filter",
      q: "once",
      page: "once",
      from: "pass",
    },
  },
  "/cloud115": {
    perTab: { param: "tab", fallback: "overview" },
    params: {
      tab: "tab",
      view: "filter",
      category: "filter",
      state: "filter",
      show: "filter",
      folder: "once",
      status: "filter",
      problem: "filter",
      job: "filter",
      sort: "sort",
      order: "sort",
      q: "once",
      page: "once",
    },
  },
  "/transcode": {
    perTab: { param: "tab", fallback: "queue" },
    params: {
      tab: "tab",
      status: "filter",
      show: "filter",
      view: "filter",
      sort: "sort",
      order: "sort",
      folder: "once",
      q: "once",
      page: "once",
    },
  },
  // 待办: 只记排序, 页签与状态每次从默认开始.
  "/nfo-reviews": {
    perTab: { param: "tab", fallback: "identity" },
    params: {
      sort: "sort",
      order: "sort",
      problemSort: "sort",
      problemOrder: "sort",
      staleSort: "sort",
      staleOrder: "sort",
      tab: "once",
      status: "once",
      view: "once",
      focus: "once",
      film: "once",
      page: "once",
      problemOpen: "once",
      staleOpen: "once",
      problemPage: "once",
      stalePage: "once",
    },
  },
};

/** 带地址参数而不记的页面: 待办与进度、设置与说明、详情页 (只有来处). */
export const NOT_REMEMBERED_PAGES: readonly string[] = [
  "/tasks",
  "/data",
  "/settings",
  "/manual",
  "/actors/$actorId",
  "/meta/$metadataId",
  "/catalog/$kind/$facetId",
  "/series-gaps/$facetId",
  "/series-gaps/catalog/$catalogId",
];

/**
 * 页签各有自己地址的页面 (片库、RSS、助理、分类): 侧栏进入时回到上次停留的页签. 键是侧栏那一项的地址.
 * 详情页不在此列: 从详情页离开不改变「上次在哪个页签」.
 */
export const SECTION_PAGES: Readonly<Record<string, readonly string[]>> = {
  "/meta": ["/meta", "/series-gaps"],
  "/feeds": ["/feeds", "/feeds/sources"],
  "/": ["/", "/saved-queries"],
  "/catalog": ["/catalog", "/catalog/$kind"],
};
