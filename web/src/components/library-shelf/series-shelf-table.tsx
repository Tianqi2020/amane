// (fork) 片库「系列」页签的列表模式: 每个系列一行. 表头点「系列 / 影片数 / 发行时间」排序.
import { Anchor, Table, Text } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import type { SeriesShelfItem, SeriesShelfSort, SortOrder } from "@/client/types.gen";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SortableTh } from "@/components/common/sortable-th";
import { ShownName } from "@/components/localized-names/shown-name";
import { FacetFavoriteStar } from "@/components/media/facet-favorite-star";
import { shelfReleaseRange } from "@/lib/series-shelf";
import { type PageChange } from "@/hooks/use-page-in-range";

export function SeriesShelfTable({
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
  const { t } = useTranslation("metadata");
  return (
    <ListToolbar totalPages={totalPages} page={page} onChange={onPageChange}>
      <Table stickyHeader highlightOnHover verticalSpacing="sm">
        <Table.Thead>
          <Table.Tr>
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
                {row.count}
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
