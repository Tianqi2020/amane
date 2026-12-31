// (fork) 片库的「系列」页签. 与影片页签共用标题行 (视图切换、收藏按钮、设为默认) 和页签; 收藏按下只列收藏的系列,
// 没按下列片库里全部系列. 地址参数与影片页签同一份 (`lib/media/browse.ts::metaSearchSchema`), 排序另记在 series_sort / series_order.
import { Group, Text, TextInput, Title } from "@mantine/core";
import { IconSearch } from "@tabler/icons-react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useNavigate, useSearch } from "@tanstack/react-router";
import { useEffect, useMemo, useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  listSeriesShelfInfiniteOptions,
  listSeriesShelfOptions,
} from "@/client/@tanstack/react-query.gen";
import type { SeriesShelfSort } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { BrowsePageShell } from "@/components/common/browse-page-shell";
import { EnumToggle } from "@/components/common/enum-toggle";
import { InfiniteScrollSentinel } from "@/components/common/infinite-scroll-sentinel";
import { ListDefaultActions } from "@/components/common/list-default-actions";
import { CoverMarksLink } from "@/components/cover-marks/cover-marks-link"; // (fork)
import { PageSizeSelect } from "@/components/common/page-size-select";
import { SortMenu } from "@/components/common/sort-menu";
import { FilmSelectionBar, FilmSelectToggle } from "@/components/media/film-selection";
import { useConfig } from "@/hooks/use-config";
import { useFilmSelection } from "@/hooks/use-film-selection";
import { useSearchInput } from "@/hooks/use-search-input";
import { SERIES_SHELF_SORTS } from "@/lib/exhaustive-maps";
import {
  BROWSE_GC_TIME,
  flattenUniquePages,
  GRID_PREFETCH_MARGIN,
  nextOffsetPageParam,
} from "@/lib/infinite-list";
import { metaListDefaults } from "@/lib/nav-defaults";
import { SERIES_SHELF_DEFAULT_ORDER } from "@/lib/series-shelf";
import { useUIStore } from "@/stores/ui";
import { FavoriteToggle } from "./favorite-toggle";
import { LibraryTabs } from "./library-tabs";
import { SeriesShelfRows } from "./series-shelf-rows";
import { SeriesShelfTable } from "./series-shelf-table";

/** 海报模式每批取几行; 每行再各自取影片. */
const ROW_CHUNK = 10;
const VIEW_OPTIONS = ["grid", "list"] as const;
const SORT_LABEL_KEY = {
  latest: "libraryShelf.sort.latest",
  name: "libraryShelf.sort.name",
  count: "libraryShelf.sort.count",
} as const satisfies Record<SeriesShelfSort, string>;

export function LibrarySeriesPage() {
  const { t } = useTranslation(["metadata", "common"]);
  const search = useSearch({ from: "/meta/" });
  const navigate = useNavigate({ from: "/meta/" });
  const listLimit = useUIStore((s) => s.pageSizes.metaList);
  const { data: config } = useConfig();
  const edge = {
    enabled: config?.series_shelf?.edge_hover_flip === true,
    seconds: config?.series_shelf?.edge_hover_seconds ?? 3,
  };

  const isList = search.view === "list";
  const favorite = search.favorite === true;
  const sortBy = search.series_sort ?? "latest";
  const order = search.series_order ?? SERIES_SHELF_DEFAULT_ORDER[sortBy];
  const query = {
    search: search.q?.trim() || undefined,
    favorite: favorite || undefined,
    sort_by: sortBy,
    order,
  };

  const selectionScope = JSON.stringify(query);
  const selection = useFilmSelection(selectionScope);

  const [searchInput, setSearchInput] = useSearchInput(search.q);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(debounceRef.current), []);

  const rowsQuery = useInfiniteQuery({
    ...listSeriesShelfInfiniteOptions({ query: { ...query, limit: ROW_CHUNK } }),
    initialPageParam: 0,
    getNextPageParam: nextOffsetPageParam,
    gcTime: BROWSE_GC_TIME,
    enabled: !isList,
  });
  const listQuery = useQuery({
    ...listSeriesShelfOptions({
      query: { ...query, offset: (search.page - 1) * listLimit, limit: listLimit },
    }),
    enabled: isList,
  });
  const rows = useMemo(() => flattenUniquePages(rowsQuery.data?.pages), [rowsQuery.data]);
  const total = isList ? (listQuery.data?.total ?? 0) : (rowsQuery.data?.pages[0]?.total ?? 0);
  // (fork) 读取失败且没有可显示的内容: 给错误和重试, 不当成「没有系列」.
  const broken = isList
    ? listQuery.isError && listQuery.data === undefined
      ? listQuery
      : null
    : rowsQuery.isError && rows.length === 0
      ? rowsQuery
      : null;
  const emptyMessage = favorite ? t("libraryShelf.noFavoriteSeries") : t("libraryShelf.noSeries");

  function handleSearchChange(value: string) {
    setSearchInput(value);
    clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      debounceRef.current = undefined;
      void navigate({ search: (prev) => ({ ...prev, q: value.trim() || undefined, page: 1 }) });
    }, 300);
  }

  function setSort(field: SeriesShelfSort, nextOrder: "asc" | "desc") {
    void navigate({
      search: (prev) => ({ ...prev, series_sort: field, series_order: nextOrder, page: 1 }),
    });
  }

  /** 换字段用这个字段的自然方向, 同一字段再点翻转. */
  function toggleSort(field: SeriesShelfSort) {
    setSort(
      field,
      field === sortBy ? (order === "asc" ? "desc" : "asc") : SERIES_SHELF_DEFAULT_ORDER[field],
    );
  }

  return (
    <BrowsePageShell
      fill={isList}
      title={<Title order={2}>{t("common:nav.meta")}</Title>}
      actions={
        <Group gap="xs" wrap="nowrap">
          {search.view !== "list" && <CoverMarksLink /> /* (fork) */}
          <ListDefaultActions update={{ key: "meta", value: metaListDefaults(search) }} />
        </Group>
      }
      viewSwitch={
        <Group gap="sm" wrap="nowrap">
          <EnumToggle
            options={VIEW_OPTIONS}
            value={search.view}
            getLabel={(v) => (v === "list" ? t("view.list") : t("view.grid"))}
            onChange={(v) => void navigate({ search: (prev) => ({ ...prev, view: v, page: 1 }) })}
          />
          <FavoriteToggle
            active={favorite}
            onChange={(next) =>
              void navigate({
                search: (prev) => ({ ...prev, favorite: next ? true : undefined, page: 1 }),
              })
            }
          />
        </Group>
      }
      tabs={<LibraryTabs active="series" />}
      summary={
        broken ? undefined : (
          <Text size="sm" c="dimmed">
            {t("common:pagination.totalItems", { count: total })}
          </Text>
        )
      }
      search={
        <TextInput
          value={searchInput}
          onChange={(e) => handleSearchChange(e.currentTarget.value)}
          placeholder={t("libraryShelf.searchPlaceholder")}
          leftSection={<IconSearch size={16} />}
          w="100%"
        />
      }
      extras={
        isList ? undefined : (
          <>
            <FilmSelectToggle selection={selection} />
            <SortMenu
              options={SERIES_SHELF_SORTS.map((value) => ({
                value,
                label: t(SORT_LABEL_KEY[value]),
              }))}
              sortBy={sortBy}
              order={order}
              defaultSortBy="latest"
              defaultOrder="desc"
              onChange={(field, nextOrder) =>
                setSort(field, field === sortBy ? nextOrder : SERIES_SHELF_DEFAULT_ORDER[field])
              }
            />
          </>
        )
      }
      pageSize={
        isList ? (
          <PageSizeSelect
            sizeKey="metaList"
            onChanged={() => void navigate({ search: (prev) => ({ ...prev, page: 1 }) })}
          />
        ) : undefined
      }
    >
      {broken ? (
        <QueryError error={broken.error} onRetry={() => void broken.refetch()} />
      ) : isList ? (
        <SeriesShelfTable
          selectionScope={selectionScope}
          items={listQuery.data?.items ?? []}
          loading={listQuery.isLoading}
          emptyMessage={emptyMessage}
          totalPages={Math.max(1, Math.ceil(total / listLimit))}
          page={search.page}
          onPageChange={(page, options) =>
            void navigate({ search: (prev) => ({ ...prev, page }), ...options })
          }
          sortBy={sortBy}
          order={order}
          onSort={toggleSort}
        />
      ) : (
        <>
          <FilmSelectionBar selection={selection} />
          <SeriesShelfRows
            selection={selection}
            rows={rows}
            loading={rowsQuery.isLoading && rows.length === 0}
            emptyMessage={emptyMessage}
            edge={edge}
          />
          {rows.length > 0 && (
            <InfiniteScrollSentinel
              hasNextPage={Boolean(rowsQuery.hasNextPage)}
              isFetchingNextPage={rowsQuery.isFetchingNextPage}
              fetchNextPage={() => void rowsQuery.fetchNextPage()}
              prefetchMargin={GRID_PREFETCH_MARGIN}
              loadedCount={rows.length}
              loadedLabel={t("common:pagination.loadedOfTotal", {
                loaded: rows.length,
                total,
              })}
            />
          )}
        </>
      )}
    </BrowsePageShell>
  );
}
