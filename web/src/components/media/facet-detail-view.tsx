import { Alert, Anchor, Badge, Button, Group, Loader, Stack, Text, Title } from "@mantine/core";
import { IconAlertCircle, IconFilter } from "@tabler/icons-react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { type ReactNode, useMemo } from "react";
import { useTranslation } from "react-i18next";
import {
  getFacetOptions,
  listActorsOptions,
  listMetadataInfiniteOptions,
} from "@/client/@tanstack/react-query.gen";
import type { FacetKind } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { OriginCrumb } from "@/components/common/origin-crumb";
import { PageHeader } from "@/components/common/page-header";
import { FacetHeadingName } from "@/components/localized-names/localized-name-editor"; // (fork)
import { InfiniteScrollSentinel } from "@/components/common/infinite-scroll-sentinel";
import { ActorCardGrid } from "@/components/media/actor-grid";
import { FacetFavoriteStar } from "@/components/media/facet-favorite-star";
import { FilmSelectionBar, FilmSelectToggle } from "@/components/media/film-selection";
import { PosterGrid } from "@/components/media/poster-grid";
import { SeriesWorksSection } from "@/components/series/series-works-section";
import { useFilmSelection, usePosterSelection } from "@/hooks/use-film-selection";
import { isOneOf } from "@/lib/exhaustive";
import { CATALOG_FACET_KINDS, FAVORITE_FACET_KINDS } from "@/lib/exhaustive-maps";
import { FACET_FILTER_PARAM, metaSearchForFacet } from "@/lib/facets";
import {
  BROWSE_GC_TIME,
  flattenUniquePages,
  GRID_PREFETCH_MARGIN,
  nextOffsetPageParam,
} from "@/lib/infinite-list";
import { fetchAllFilms } from "@/lib/media/fetch-films";
import { useSeriesCountText } from "@/lib/series-count";

const CHUNK = 30;

/** 标签详情页的演员预览条数; 超过后在标题行给出进入演员筛选的入口. */
const ACTOR_PREVIEW = 24;

export interface FacetDetailViewProps {
  kind: string;
  facetId: string;
  /** 面包屑; 不传时为「分类 › 该类别」(分类浏览入口). */
  breadcrumbs?: ReactNode[];
  /** (fork) 来处地址 (仅分类入口使用); 有则面包屑第一节指回来处. */
  from?: string;
}

/** 分类详情主体 (fork 抽出, 供分类浏览与系列补全两个入口共用). */
export function FacetDetailView({
  kind: rawKind,
  facetId,
  breadcrumbs,
  from,
}: FacetDetailViewProps) {
  const { t } = useTranslation(["metadata", "common"]);

  const countText = useSeriesCountText();

  const id = Number(facetId);
  const validId = Number.isInteger(id) && id > 0;
  const validKind = isOneOf(CATALOG_FACET_KINDS, rawKind);
  const kind: FacetKind = validKind ? rawKind : "tag";
  const param = FACET_FILTER_PARAM[kind];

  const facetQuery = useQuery({
    ...getFacetOptions({ path: { kind, facet_id: id } }),
    enabled: validKind && validId,
  });
  const { data: facet, isLoading: facetLoading } = facetQuery;
  const filmsQuery = useInfiniteQuery({
    ...listMetadataInfiniteOptions({
      // (fork) 系列页按发行日排 (新的在前), 与下面「全部作品」的顺序一致; 别的分类沿用接口默认.
      query: {
        limit: CHUNK,
        [param]: id,
        ...(kind === "series" && { sort_by: "release" as const }),
      },
    }),
    enabled: validKind && validId,
    initialPageParam: 0,
    getNextPageParam: nextOffsetPageParam,
    gcTime: BROWSE_GC_TIME,
  });
  const { data, isLoading, hasNextPage, isFetchingNextPage, fetchNextPage } = filmsQuery;

  const items = useMemo(() => flattenUniquePages(data?.pages), [data]);
  const total = data?.pages[0]?.total ?? 0;
  const selection = useFilmSelection(`${kind}/${facetId}`);
  const posterSelection = usePosterSelection(selection, items);

  // 用户标签可挂在影片与演员两侧, 标签详情页同时列出两类; 某一类为空时整段不渲染.
  // 两个条数在各自查询 resolve 前都是 0, 因此加载期不能据此判定为空: 影片分区照常渲染
  // (PosterGrid 自带骨架), 空状态须等两侧都加载完, 否则冷加载会先闪一行「空」再被内容替换.
  const isUserTag = kind === "user_tag";
  const actorQuery = useQuery({
    ...listActorsOptions({ query: { limit: ACTOR_PREVIEW, user_tag_ids: [id] } }),
    enabled: isUserTag && validId,
  });
  const { data: actorData, isLoading: actorLoading } = actorQuery;
  const actorItems = actorData?.items ?? [];
  const actorTotal = actorData?.total ?? 0;
  const showFilms = !isUserTag || isLoading || total > 0;
  const showActors = isUserTag && actorTotal > 0;
  // (fork) 读取失败要说出来, 不能当成「没有数据」.
  const failed = [facetQuery, filmsQuery, actorQuery].find((query) => query.isError);
  const showEmpty =
    isUserTag && !failed && !isLoading && !actorLoading && total === 0 && actorTotal === 0;

  if (!validKind || !validId) {
    return (
      <Alert color="red" icon={<IconAlertCircle size={18} />}>
        {t("common:status.error")}
      </Alert>
    );
  }

  return (
    <Stack gap="md">
      <PageHeader
        breadcrumbs={
          breadcrumbs ?? [
            <OriginCrumb
              key="catalog"
              from={from}
              fallbackTo="/catalog"
              fallbackLabel={t("browse.title")}
            />,
            <Link
              key="kind"
              to="/catalog/$kind"
              params={{ kind }}
              style={{ textDecoration: "none" }}
            >
              <Anchor component="span" size="sm">
                {t(`browse.kinds.${kind}`)}
              </Anchor>
            </Link>,
          ]
        }
        title={
          <Group component="span" gap="xs" align="center" wrap="nowrap">
            {facetLoading ? (
              <Loader size="sm" />
            ) : (
              <FacetHeadingName kind={kind} name={facet?.name} />
            )}
            {/* 窄屏列表视图没有动作列, 收藏一律在这里操作. */}
            {facet && isOneOf(FAVORITE_FACET_KINDS, kind) && (
              <FacetFavoriteStar kind={kind} facetId={facet.id} isFavorite={facet.is_favorite} />
            )}
          </Group>
        }
        count={
          facet && !isUserTag
            ? countText(facet.count, facet.series_owned, facet.series_total) +
              (facet.inactive ? ` · ${t("browse.inactiveSeries")}` : "")
            : undefined
        }
        actions={
          <>
            {total > 0 && <FilmSelectToggle selection={selection} />}
            <Link
              to="/meta"
              search={metaSearchForFacet(kind, id)}
              style={{ textDecoration: "none" }}
            >
              <Button variant="default" leftSection={<IconFilter size={16} />} component="span">
                {t("browse.filterInMeta")}
              </Button>
            </Link>
          </>
        }
      />

      {failed && <QueryError error={failed.error} onRetry={() => void failed.refetch()} />}

      {showFilms && !(filmsQuery.isError && items.length === 0) && (
        <Stack gap="xs">
          {isUserTag && (
            <Group gap="xs" align="center">
              <Title order={3}>{t("browse.tagFilms")}</Title>
              {!isLoading && <Badge variant="light">{total}</Badge>}
            </Group>
          )}
          <FilmSelectionBar
            selection={selection}
            loaded={items}
            // 系列的影片有限, 「全选」选中整个系列; 标签、片商可能有上万部, 只选已加载的.
            all={
              kind === "series"
                ? { total, fetch: () => fetchAllFilms({ series_id: [id] }) }
                : undefined
            }
          />
          <PosterGrid
            selection={posterSelection}
            items={items}
            loading={isLoading && items.length === 0}
            emptyMessage={t("empty")}
          />
          {items.length > 0 && (
            <InfiniteScrollSentinel
              hasNextPage={Boolean(hasNextPage)}
              isFetchingNextPage={isFetchingNextPage}
              fetchNextPage={() => void fetchNextPage()}
              prefetchMargin={GRID_PREFETCH_MARGIN}
              loadedCount={items.length}
              loadedLabel={t("common:pagination.loadedOfTotal", { loaded: items.length, total })}
            />
          )}
        </Stack>
      )}

      {kind === "series" && <SeriesWorksSection seriesId={id} />}

      {showActors && (
        <Stack gap="xs">
          <Group gap="xs" align="center">
            <Title order={3}>{t("browse.tagActors")}</Title>
            <Badge variant="light">{actorTotal}</Badge>
            {actorTotal > actorItems.length && (
              <Link
                to="/actors"
                // (fork) 演员列表页默认隐藏零作品演员; 从标签进入时带上, 让数量与预览一致
                search={{ user_tag_id: [id], gender: [], filmless: "show" }}
                style={{ textDecoration: "none" }}
              >
                <Anchor component="span" size="sm">
                  {t("actors.viewAll", { count: actorTotal })}
                </Anchor>
              </Link>
            )}
          </Group>
          <ActorCardGrid items={actorItems} />
        </Stack>
      )}

      {showEmpty && (
        <Text c="dimmed" size="sm">
          {t("common:status.empty")}
        </Text>
      )}
    </Stack>
  );
}
