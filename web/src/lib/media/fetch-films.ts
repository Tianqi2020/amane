import { listMetadata } from "@/client/sdk.gen";
import type { ListMetadataData, MetadataListItem } from "@/client/types.gen";
import { flattenUniquePages } from "@/lib/infinite-list";

/** 列表接口单页的上限. */
const PAGE = 200;

type FilmFilter = Omit<
  NonNullable<ListMetadataData["query"]>,
  "limit" | "offset" | "sort_by" | "order"
>;

/** (fork) 取回符合条件的全部影片 (逐页取完, 按番号排), 供「整个系列」这类批量操作. */
export async function fetchAllFilms(
  filter: FilmFilter,
  signal?: AbortSignal,
): Promise<MetadataListItem[]> {
  const pages: { items: MetadataListItem[] }[] = [];
  let loaded = 0;
  for (;;) {
    const { data } = await listMetadata({
      query: { ...filter, sort_by: "number", order: "asc", limit: PAGE, offset: loaded },
      signal,
      throwOnError: true,
    });
    pages.push(data);
    loaded += data.items.length;
    if (loaded >= data.total || data.items.length === 0) return flattenUniquePages(pages);
  }
}
