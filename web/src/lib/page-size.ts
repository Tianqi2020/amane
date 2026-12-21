/** (fork) 「全部」: 等于 facets 列表接口的单页上限 (`api/support/facet_covers.py::FACET_LIST_MAX`), 一页取完. */
export const PAGE_SIZE_ALL = 100_000;

/** 各列表表面的页大小选项 - catalog 两种视图带「全部」(fork), 其余对齐 media/metadata/tasks (200). */
export const PAGE_SIZE_OPTIONS = {
  metaList: [20, 50, 100, 200],
  catalogList: [20, 50, 100, 200, 500, PAGE_SIZE_ALL],
  catalogKind: [50, 100, 200, 500, 1000, PAGE_SIZE_ALL],
  actorsList: [20, 50, 100, 200],
  libraryMedia: [20, 50, 100, 200],
  feedItems: [20, 50, 100, 200],
  feedSources: [20, 50, 100, 200],
  tasks: [20, 50, 100, 200],
  savedQuery: [20, 50, 100, 200],
} as const;

export type PageSizeKey = keyof typeof PAGE_SIZE_OPTIONS;

export type PageSize = (typeof PAGE_SIZE_OPTIONS)[PageSizeKey][number];

export const DEFAULT_PAGE_SIZES = {
  metaList: 50,
  catalogList: 50,
  catalogKind: 500,
  actorsList: 50,
  libraryMedia: 20,
  feedItems: 50,
  feedSources: 50,
  tasks: 50,
  savedQuery: 50,
} as const satisfies { [K in PageSizeKey]: (typeof PAGE_SIZE_OPTIONS)[K][number] };

export function clampPageSize(key: PageSizeKey, value: number): PageSize {
  const options = PAGE_SIZE_OPTIONS[key] as readonly number[];
  if (options.includes(value)) {
    return value as PageSize;
  }
  return DEFAULT_PAGE_SIZES[key];
}
