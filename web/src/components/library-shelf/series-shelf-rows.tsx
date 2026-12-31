// (fork) 片库「系列」页签的海报模式: 每个系列一行. 行滚到附近才取这个系列的影片 (最新的在前), 取过的留在缓存里.
import { Anchor, Group, Skeleton, Stack, Text, Title, useMatches } from "@mantine/core";
import { IconChevronRight } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useCallback, useState } from "react";
import { useTranslation } from "react-i18next";
import { listMetadataOptions } from "@/client/@tanstack/react-query.gen";
import type { MetadataListItem, SeriesShelfItem } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { ShownName } from "@/components/localized-names/shown-name";
import { FacetFavoriteStar } from "@/components/media/facet-favorite-star";
import { FilmGroupCheckbox } from "@/components/media/film-selection";
import { type FilmSelection, usePosterSelection } from "@/hooks/use-film-selection";
import { fetchAllFilms } from "@/lib/media/fetch-films";
import { useSeriesCountText } from "@/lib/series-count";
import { SHELF_PER_ROW, SHELF_ROW_FILM_LIMIT } from "@/lib/series-shelf";
import { type ShelfEdgeHover, ShelfCarousel } from "./shelf-carousel";

/** 行进入视口前多少像素开始取影片. */
const PREFETCH_MARGIN = "600px 0px";

const NO_FILMS: readonly MetadataListItem[] = [];

/** 元素第一次进入视口 (含预取边距) 后恒为真; 没有 IntersectionObserver 的环境直接算看到了. */
function useSeenOnce(rootMargin: string) {
  const [seen, setSeen] = useState(false);
  const ref = useCallback(
    (node: HTMLElement | null) => {
      if (node == null) return;
      if (typeof IntersectionObserver === "undefined") {
        setSeen(true);
        return;
      }
      const observer = new IntersectionObserver(
        (entries) => {
          if (!entries.some((entry) => entry.isIntersecting)) return;
          setSeen(true);
          observer.disconnect();
        },
        { rootMargin },
      );
      observer.observe(node);
      return () => observer.disconnect();
    },
    [rootMargin],
  );
  return { ref, seen };
}

function SeriesShelfRow({
  row,
  perRow,
  edge,
  selection,
}: {
  row: SeriesShelfItem;
  perRow: number;
  edge: ShelfEdgeHover;
  selection: FilmSelection;
}) {
  const { t } = useTranslation("metadata");
  const countText = useSeriesCountText();
  const { ref, seen } = useSeenOnce(PREFETCH_MARGIN);

  const films = useQuery({
    ...listMetadataOptions({
      query: {
        series_id: [row.id],
        sort_by: "release",
        order: "desc",
        limit: SHELF_ROW_FILM_LIMIT,
      },
    }),
    enabled: seen && row.count > 0,
  });
  const items = films.data?.items ?? NO_FILMS;
  const posterSelection = usePosterSelection(selection, items);

  return (
    <Stack ref={ref} component="section" gap="xs">
      <Group gap="xs" wrap="nowrap">
        {selection.active && row.count > 0 && (
          <FilmGroupCheckbox
            selection={selection}
            loaded={items}
            all={{
              total: films.data?.total ?? row.count,
              fetch: () => fetchAllFilms({ series_id: [row.id] }),
            }}
            label={t("batchDiscard.selectSeriesNamed", { name: row.name })}
          />
        )}
        <FacetFavoriteStar kind="series" facetId={row.id} isFavorite={row.is_favorite} />
        <Title order={4} lineClamp={1} style={{ minWidth: 0 }}>
          <ShownName kind="series" name={row.name} />
        </Title>
        <Text size="sm" c="dimmed" style={{ whiteSpace: "nowrap" }}>
          {countText(row.count, row.owned_works, row.total_works)}
          {row.studio ? (
            <>
              {" · "}
              <ShownName kind="studio" name={row.studio} />
            </>
          ) : null}
        </Text>
        <Link
          to="/catalog/$kind/$facetId"
          params={{ kind: "series", facetId: String(row.id) }}
          style={{ marginLeft: "auto", textDecoration: "none", whiteSpace: "nowrap" }}
        >
          <Anchor
            component="span"
            size="sm"
            style={{ display: "inline-flex", alignItems: "center", gap: 2 }}
          >
            {t("libraryShelf.openSeries")}
            <IconChevronRight size={14} />
          </Anchor>
        </Link>
      </Group>
      {row.count === 0 ? (
        <Text size="sm" c="dimmed">
          {t("libraryShelf.noFilmsInSeries")}
        </Text>
      ) : films.isSuccess ? (
        <ShelfCarousel items={items} perRow={perRow} edge={edge} selection={posterSelection} />
      ) : films.isError ? (
        <QueryError error={films.error} onRetry={() => void films.refetch()} />
      ) : (
        <Skeleton h={220} radius="md" />
      )}
    </Stack>
  );
}

export function SeriesShelfRows({
  rows,
  loading,
  emptyMessage,
  edge,
  selection,
}: {
  rows: readonly SeriesShelfItem[];
  loading: boolean;
  emptyMessage: string;
  edge: ShelfEdgeHover;
  selection: FilmSelection;
}) {
  const perRow = useMatches(SHELF_PER_ROW);
  if (loading) {
    return (
      <Stack gap="xl">
        {Array.from({ length: 3 }, (_, i) => (
          <Stack key={i} gap="xs">
            <Skeleton h={20} w="30%" />
            <Skeleton h={220} radius="md" />
          </Stack>
        ))}
      </Stack>
    );
  }
  if (rows.length === 0) {
    return (
      <Text c="dimmed" size="sm" ta="center" py="xl">
        {emptyMessage}
      </Text>
    );
  }
  return (
    <Stack gap="xl">
      {rows.map((row) => (
        <SeriesShelfRow key={row.id} row={row} perRow={perRow} edge={edge} selection={selection} />
      ))}
    </Stack>
  );
}
