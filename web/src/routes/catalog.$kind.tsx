import { Alert, Badge, Collapse, Group, Text, TextInput, Title } from "@mantine/core";
import { IconAlertCircle, IconFilter, IconSearch } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, Link, stripSearchParams } from "@tanstack/react-router";
import { useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { listFacetsOptions } from "@/client/@tanstack/react-query.gen";
import type { FacetKind, FacetResponse, FacetSortField } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { BrowsePageShell } from "@/components/common/browse-page-shell";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListPagination } from "@/components/common/list-pagination";
import { PageSizeSelect } from "@/components/common/page-size-select";
import { SortMenu } from "@/components/common/sort-menu";
import { TriStateSegment } from "@/components/common/tri-state-segment";
import { FacetDedupButton } from "@/components/metadata/facet-dedup-button";
import { FacetNamesButton } from "@/components/metadata/facet-names-panel";
import { LockedFacetButton } from "@/components/metadata/locked-facet-button"; // (fork)
import { TagManagementButton } from "@/components/metadata/tag-management-panel"; // (fork)
import { UserTagCreateButton } from "@/components/metadata/user-tag-create-button"; // (fork)
import { CatalogFacetPosterGrid } from "@/components/media/catalog-facet-poster-grid"; // (fork)
import { CatalogKindTabs } from "@/components/media/catalog-kind-tabs";
import { CatalogFacetTable } from "@/components/media/catalog-facet-table";
import { FacetFavoriteMark } from "@/components/media/facet-favorite-star";
import { isOneOf } from "@/lib/exhaustive";
import {
  CATALOG_FACET_KINDS,
  FACET_DEDUP_KINDS,
  FACET_SORT_FIELDS,
  FAVORITE_FACET_KINDS,
  SORT_ORDERS,
} from "@/lib/exhaustive-maps";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { useUIStore } from "@/stores/ui";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ShownName } from "@/components/localized-names/shown-name"; // (fork)
import { InactiveSeriesBadge } from "@/components/media/inactive-series-badge"; // (fork)

// (fork) grid: 海报模式 (每个分类一张卡, 见 `CatalogFacetPosterGrid`).
const CATALOG_VIEWS = ["cloud", "list", "grid"] as const;

const catalogKindSearchSchema = z.object({
  q: z.string().optional(),
  view: z.enum(CATALOG_VIEWS).catch("list").default("list"),
  sort_by: z.enum(FACET_SORT_FIELDS).optional(),
  order: z.enum(SORT_ORDERS).optional(),
  // 三态: 省略为不限; 默认解析器不解析 'true' / 'false', 只能是字符串枚举.
  favorite: z.enum(["true", "false"]).optional(),
  page: z.coerce.number().int().min(1).catch(1).default(1),
});

export const Route = createFileRoute("/catalog/$kind")({
  validateSearch: catalogKindSearchSchema,
  search: { middlewares: [stripSearchParams({ view: "list", page: 1 })] },
  component: CatalogKindPage,
});

function chipSize(count: number, max: number): number {
  if (max <= 0) return 13;
  const t = Math.log1p(count) / Math.log1p(max);
  return Math.round(12 + t * 10);
}

function FacetChip({
  facet,
  kind,
  maxCount,
}: {
  facet: FacetResponse;
  kind: FacetKind;
  maxCount: number;
}) {
  const size = chipSize(facet.count, maxCount);
  return (
    <Link
      to="/catalog/$kind/$facetId"
      params={{ kind, facetId: String(facet.id) }}
      style={{ textDecoration: "none" }}
    >
      <Badge
        variant="light"
        size="lg"
        radius="xl"
        style={{
          fontSize: size,
          fontWeight: 500,
          paddingInline: 10 + (size - 12),
          paddingBlock: 6 + (size - 12) / 2,
          cursor: "pointer",
          textTransform: "none",
        }}
      >
        {facet.is_favorite && (
          <Text span c="yellow" mr={4} style={{ display: "inline-flex", verticalAlign: "middle" }}>
            <FacetFavoriteMark />
          </Text>
        )}
        <ShownName kind={kind} name={facet.name} /> {/* (fork) 名称中文版 */}
        <Text span c="dimmed" size="xs" ml={6} style={{ fontSize: Math.max(10, size - 3) }}>
          ({facet.count})
        </Text>
        <InactiveSeriesBadge inactive={facet.inactive} />
      </Badge>
    </Link>
  );
}

function CatalogKindPage() {
  const { kind: rawKind } = Route.useParams();
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const { t } = useTranslation(["metadata", "common"]);
  const cloudLimit = useUIStore((s) => s.pageSizes.catalogKind);
  const listLimit = useUIStore((s) => s.pageSizes.catalogList);
  const narrow = useNarrowViewport("md");

  const [searchInput, setSearchInput] = useState(search.q ?? "");
  // 带筛选进入时直接展开高级筛选区, 否则筛选项藏在折叠面板里而列表已被过滤.
  // (fork) 带着上次的筛选进来时直接展开, 看得见才好清除.
  const [advancedOpen, setAdvancedOpen] = useState(search.favorite != null);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const validKind = isOneOf(CATALOG_FACET_KINDS, rawKind);
  const kind: FacetKind = validKind ? rawKind : "tag";
  const isList = search.view === "list";
  const isGrid = search.view === "grid"; // (fork) 海报模式与列表共用每页条数
  const limit = isList || isGrid ? listLimit : cloudLimit;
  const offset = (search.page - 1) * limit;
  // 不支持收藏的分类不发该参数: 陈旧 URL 上的 favorite 不会打到 400.
  const supportsFavorite = isOneOf(FAVORITE_FACET_KINDS, kind);
  const favoriteFilter =
    search.favorite === "true" ? true : search.favorite === "false" ? false : null;

  const query = useQuery({
    ...listFacetsOptions({
      path: { kind },
      query: {
        search: search.q || undefined,
        favorite: supportsFavorite ? (favoriteFilter ?? undefined) : undefined,
        offset,
        limit,
        sort_by: search.sort_by ?? "name",
        order: search.order ?? "asc",
        with_cover: isGrid || undefined, // (fork)
      },
    }),
    enabled: validKind,
  });
  const { data, isLoading } = query;

  const maxCount = useMemo(
    () => Math.max(0, ...(data?.items.map((i) => i.count) ?? [0])),
    [data?.items],
  );

  if (!validKind) {
    return (
      <Alert color="red" icon={<IconAlertCircle size={18} />}>
        {t("common:status.error")}
      </Alert>
    );
  }

  function handleSearchChange(v: string) {
    setSearchInput(v);
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      void navigate({ search: (prev) => ({ ...prev, q: v.trim() || undefined, page: 1 }) });
    }, 300);
  }

  function handleSort(field: FacetSortField) {
    void navigate({
      search: (prev) => {
        if ((prev.sort_by ?? "name") === field) {
          const nextOrder = (prev.order ?? "asc") === "asc" ? "desc" : "asc";
          return { ...prev, sort_by: field, order: nextOrder, page: 1 };
        }
        return {
          ...prev,
          sort_by: field,
          order: field === "count" ? "desc" : "asc",
          page: 1,
        };
      },
    });
  }

  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / limit));

  return (
    <BrowsePageShell
      fill={isList}
      title={<Title order={2}>{t("browse.title")}</Title>}
      tabs={<CatalogKindTabs active={kind} />}
      viewSwitch={
        <EnumToggle
          options={CATALOG_VIEWS}
          value={search.view}
          onChange={(v) => void navigate({ search: (prev) => ({ ...prev, view: v, page: 1 }) })}
          getLabel={(v) => t(`view.${v}`)}
        />
      }
      summary={
        <Text size="sm" c="dimmed">
          {t("common:pagination.totalItems", { count: total })}
        </Text>
      }
      search={
        <TextInput
          value={searchInput}
          onChange={(e) => handleSearchChange(e.currentTarget.value)}
          placeholder={t("browse.searchPlaceholder")}
          leftSection={<IconSearch size={16} />}
          w="100%"
        />
      }
      extras={
        <Group gap="xs" wrap="nowrap">
          {isOneOf(FACET_DEDUP_KINDS, kind) && <FacetDedupButton kind={kind} />}
          {(kind === "studio" || kind === "publisher") && <FacetNamesButton kind={kind} />}
          {kind === "tag" && <TagManagementButton />}
          {kind !== "user_tag" && <LockedFacetButton key={kind} kind={kind} />} {/* (fork) */}
          {kind === "user_tag" && <UserTagCreateButton />}
          {/* 窄屏的筛选在底部面板里常驻展开, 该开关只在宽屏有意义. */}
          {narrow || !supportsFavorite ? null : (
            <HintedActionIcon
              variant={advancedOpen || favoriteFilter != null ? "filled" : "default"}
              size={36}
              onClick={() => setAdvancedOpen((v) => !v)}
              label={t("search.advanced")}
            >
              <IconFilter size={16} />
            </HintedActionIcon>
          )}
          {!isList && (
            <SortMenu
              options={[
                { value: "name", label: t("manage.name") },
                { value: "count", label: t("manage.count") },
              ]}
              sortBy={search.sort_by}
              order={search.order}
              defaultSortBy="name"
              defaultOrder="asc"
              onChange={(sort_by, order) =>
                void navigate({
                  search: (prev) => ({ ...prev, sort_by, order, page: 1 }),
                })
              }
            />
          )}
        </Group>
      }
      filterOpened={advancedOpen}
      onFilterOpenedChange={setAdvancedOpen}
      filterPanel={
        supportsFavorite ? (
          <Collapse expanded>
            <TriStateSegment
              label={t("favorite.filterLabel")}
              value={search.favorite}
              anyLabel={t("favorite.filterAny")}
              yesLabel={t("favorite.filterYes")}
              noLabel={t("favorite.filterNo")}
              onChange={(favorite) =>
                void navigate({ search: (prev) => ({ ...prev, favorite, page: 1 }) })
              }
            />
          </Collapse>
        ) : undefined
      }
      pageSize={
        <PageSizeSelect
          sizeKey={isList || isGrid ? "catalogList" : "catalogKind"}
          onChanged={() => void navigate({ search: (prev) => ({ ...prev, page: 1 }) })}
        />
      }
    >
      {/* (fork) 读取失败且没有数据: 给错误和重试, 三种视图都不显示成空 */}
      {query.isError && data === undefined ? (
        <QueryError error={query.error} onRetry={() => void query.refetch()} />
      ) : isList ? (
        <CatalogFacetTable
          // 可见集合变了就清空多选, 但组件不重挂载: 局部状态 (新建标签名) 不该被筛选动作抹掉.
          selectionScope={`${kind}:${search.q ?? ""}:${supportsFavorite ? (search.favorite ?? "") : ""}:${search.sort_by ?? "name"}:${search.order ?? "asc"}`}
          kind={kind}
          items={data?.items ?? []}
          isLoading={isLoading}
          total={total}
          page={search.page}
          sortBy={search.sort_by}
          order={search.order}
          onPageChange={(page, options) =>
            void navigate({ search: (prev) => ({ ...prev, page }), ...options })
          }
          onSort={handleSort}
        />
      ) : isGrid ? (
        <>
          <CatalogFacetPosterGrid
            kind={kind}
            items={data?.items ?? []}
            covers={data?.covers}
            loading={isLoading}
          />
          <Group justify="center" mt={totalPages > 1 ? "md" : 0}>
            <ListPagination
              totalPages={totalPages}
              page={search.page}
              onChange={(page, options) =>
                void navigate({ search: (prev) => ({ ...prev, page }), ...options })
              }
            />
          </Group>
        </>
      ) : (
        <>
          <Group gap="sm" align="center">
            {(data?.items ?? []).map((facet) => (
              <FacetChip key={facet.id} facet={facet} kind={kind} maxCount={maxCount} />
            ))}
          </Group>

          {!isLoading && (data?.items.length ?? 0) === 0 && (
            <Text c="dimmed" size="sm" ta="center" py="xl">
              {t("common:status.empty")}
            </Text>
          )}

          <Group justify="center" mt={totalPages > 1 ? "md" : 0}>
            <ListPagination
              totalPages={totalPages}
              page={search.page}
              onChange={(page, options) =>
                void navigate({ search: (prev) => ({ ...prev, page }), ...options })
              }
            />
          </Group>
        </>
      )}
    </BrowsePageShell>
  );
}
