// (fork) 片库「系列」页签的列表模式: 每个系列一行. 表头点「系列 / 影片数 / 发行时间」排序.
// 勾选系列后可批量弃置它们的全部影片; 确认弹窗里逐部列出, 可以再去掉个别几部.
import { Anchor, Checkbox, Table, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { listMetadataQueryKey } from "@/client/@tanstack/react-query.gen";
import type { SeriesShelfItem, SeriesShelfSort, SortOrder } from "@/client/types.gen";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SelectionBar } from "@/components/common/selection-bar";
import { SortableTh } from "@/components/common/sortable-th";
import { ShownName } from "@/components/localized-names/shown-name";
import { FacetFavoriteStar } from "@/components/media/facet-favorite-star";
import { FilmBatchActions } from "@/components/media/film-selection";
import { useIdSelection } from "@/hooks/use-id-selection";
import { type PageChange } from "@/hooks/use-page-in-range";
import { fetchAllFilms } from "@/lib/media/fetch-films";
import { shelfReleaseRange } from "@/lib/series-shelf";
import { countRatio } from "@/lib/series-count";

export function SeriesShelfTable({
  selectionScope,
  items,
  loading,
  emptyMessage,
  totalPages,
  page,
  onPageChange,
  sortBy,
  order,
  onSort,
}: {
  /** 决定可见系列的全部条件 (页码除外), 一变就清空勾选. */
  selectionScope: string;
  items: readonly SeriesShelfItem[];
  loading: boolean;
  emptyMessage: string;
  totalPages: number;
  page: number;
  onPageChange: PageChange;
  sortBy: SeriesShelfSort;
  order: SortOrder;
  onSort: (field: SeriesShelfSort) => void;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const { selected, selectedIds, toggleOne, toggleAll, isAllSelected, clear } =
    useIdSelection(selectionScope);
  const pageIds = items.map((row) => row.id);
  const allSelected = isAllSelected(pageIds);
  // 键接在影片列表的键之后: 弃置、刮削完成时刷新影片列表, 这里跟着刷新.
  const films = useQuery({
    queryKey: [...listMetadataQueryKey(), "series-films", selectedIds],
    queryFn: ({ signal }) => fetchAllFilms({ series_id: selectedIds }, signal),
    enabled: selectedIds.length > 0,
  });
  const selectedFilms = selectedIds.length > 0 ? (films.data ?? []) : [];

  return (
    <ListToolbar
      totalPages={totalPages}
      page={page}
      onChange={(next, options) => {
        clear();
        onPageChange(next, options);
      }}
      header={
        <SelectionBar
          count={selected.size}
          hint={
            films.isError
              ? t("common:status.error")
              : films.data === undefined
                ? t("batchDiscard.seriesFilmsLoading")
                : t("batchDiscard.seriesFilms", { count: films.data.length })
          }
        >
          <FilmBatchActions films={selectedFilms} onSubmitted={clear} />
        </SelectionBar>
      }
    >
      <Table stickyHeader highlightOnHover verticalSpacing="sm">
        <Table.Thead>
          <Table.Tr>
            <Table.Th w={40}>
              <Checkbox
                checked={allSelected}
                indeterminate={!allSelected && selected.size > 0}
                disabled={items.length === 0}
                onChange={() => toggleAll(pageIds)}
                aria-label={t("batchDiscard.selectAllSeries")}
              />
            </Table.Th>
            <Table.Th w={44} aria-label={t("favorite.filterLabel")} />
            <SortableTh
              field="name"
              label={t("libraryShelf.columns.series")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="count"
              label={t("libraryShelf.columns.count")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
              w={100}
              ta="right"
            />
            <Table.Th visibleFrom="md">{t("libraryShelf.columns.studio")}</Table.Th>
            <SortableTh
              field="latest"
              label={t("libraryShelf.columns.release")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
              w={200}
              visibleFrom="sm"
            />
            <Table.Th w={130}>{t("libraryShelf.columns.latest")}</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {items.map((row) => (
            <Table.Tr key={row.id}>
              <Table.Td>
                <Checkbox
                  checked={selected.has(row.id)}
                  onChange={() => toggleOne(row.id)}
                  aria-label={t("batchDiscard.selectSeriesNamed", { name: row.name })}
                />
              </Table.Td>
              <Table.Td>
                <FacetFavoriteStar kind="series" facetId={row.id} isFavorite={row.is_favorite} />
              </Table.Td>
              <Table.Td>
                <Link
                  to="/catalog/$kind/$facetId"
                  params={{ kind: "series", facetId: String(row.id) }}
                  style={{ textDecoration: "none", color: "inherit" }}
                >
                  <Text component="span" size="sm" fw={600} lineClamp={1}>
                    <ShownName kind="series" name={row.name} />
                  </Text>
                </Link>
              </Table.Td>
              <Table.Td ta="right" ff="monospace">
                {countRatio(row.count, row.owned_works, row.total_works)}
              </Table.Td>
              <Table.Td visibleFrom="md">
                {row.studio ? <ShownName kind="studio" name={row.studio} /> : null}
              </Table.Td>
              <Table.Td visibleFrom="sm" ff="monospace" c="dimmed">
                {shelfReleaseRange(row.release_first, row.release_last)}
              </Table.Td>
              <Table.Td ff="monospace">
                {row.latest_id != null && row.latest_number ? (
                  <Link
                    to="/meta/$metadataId"
                    params={{ metadataId: String(row.latest_id) }}
                    style={{ textDecoration: "none" }}
                  >
                    <Anchor component="span" size="sm" ff="monospace">
                      {row.latest_number}
                    </Anchor>
                  </Link>
                ) : null}
              </Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      {!loading && items.length === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="xl">
          {emptyMessage}
        </Text>
      )}
    </ListToolbar>
  );
}
