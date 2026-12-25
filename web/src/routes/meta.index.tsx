import { Alert, Button, Group, Text, TextInput, Title } from "@mantine/core";
import { EnumToggle } from "@/components/common/enum-toggle";
import {
  IconPlayerPause,
  IconArrowLeft,
  IconArrowRight,
  IconFilter,
  IconRefresh,
  IconSearch,
  IconSparkles,
} from "@tabler/icons-react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  listLibrariesOptions,
  listMetadataInfiniteOptions,
  listMetadataOptions,
  semanticStatusOptions,
} from "@/client/@tanstack/react-query.gen";
import type {
  EmbeddingKind,
  FacetKind,
  ListMetadataData,
  MetadataMatchGroup,
  MetadataSortField,
  SemanticHitInfo,
} from "@/client/types.gen";
import { BrowsePageShell } from "@/components/common/browse-page-shell";
import {
  CompilationFilterChip,
  type CompilationFilters,
  CompilationFilterSection,
  isCompilationFilterActive,
  NO_COMPILATION_FILTER,
} from "@/components/compilation/compilation-filter"; // (fork)
import {
  BrowseFilterChip,
  BrowseFilterGroup,
  BrowseFilterSummary,
} from "@/components/common/browse-filter-summary";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { InfiniteScrollSentinel } from "@/components/common/infinite-scroll-sentinel";
import { ListDefaultActions } from "@/components/common/list-default-actions";
import { CoverMarksLink } from "@/components/cover-marks/cover-marks-link"; // (fork)
import { PageSizeSelect } from "@/components/common/page-size-select";
import { SortMenu } from "@/components/common/sort-menu";
import { BrowseAppliedFacetGroup } from "@/components/media/browse-applied-facet-group";
import {
  FacetFilterControls,
  type FilePhaseFilters,
  type PerformerFlagFilters,
  type PlotTranslationState,
  type HasFilesFilter,
} from "@/components/media/facet-filter-controls";
import {
  type CompletenessFilter,
  type CompletenessMode,
} from "@/components/media/completeness-filter";
import { MetaTable } from "@/components/media/meta-table";
import { listMetadata } from "@/client/sdk.gen";
import { DeleteAllDiscardedDataButton } from "@/components/metadata/discarded-data-delete";
import { FilmSelectionBar, FilmSelectToggle } from "@/components/media/film-selection"; // (fork)
import { RetranslatePlotButton } from "@/components/metadata/retranslate-plot-button";
import { PosterGrid } from "@/components/media/poster-grid";
import { useFilmSelection, usePosterSelection } from "@/hooks/use-film-selection"; // (fork)
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { useResettingState } from "@/hooks/use-resetting-state";
import { EMBEDDING_KINDS, FACET_KINDS } from "@/lib/exhaustive-maps";
import { FACET_FILTER_PARAM, type FacetFilters, facetIdsOf, removeFacetId } from "@/lib/facets";
import {
  BROWSE_GC_TIME,
  flattenUniquePages,
  GRID_PREFETCH_MARGIN,
  nextOffsetPageParam,
} from "@/lib/infinite-list";
import {
  clearMetadataBrowseFilters,
  isMetadataMatchKind,
  metaSearchSchema,
  METADATA_SORT_OPTIONS,
  newRandomSeed,
  normalizeMetadataMatchAny,
  UNORDERED_SORT_FIELDS,
} from "@/lib/media/browse";
import { metaListDefaults } from "@/lib/nav-defaults";
import { toneColor } from "@/lib/ui-colors";
import { useUIStore } from "@/stores/ui";
import { ProcessingHoldImportError } from "@/components/metadata/processing-hold"; // (fork)
import { FavoriteToggle } from "@/components/library-shelf/favorite-toggle"; // (fork)
import { LibrarySeriesPage } from "@/components/library-shelf/library-series-page"; // (fork)
import { LibraryTabs } from "@/components/library-shelf/library-tabs"; // (fork)
import classes from "./meta.module.css";

const FILTERED_IDS_LIMIT = 5000;
const CHUNK = 30;

const VIEW_OPTIONS = ["grid", "list"] as const;
const SEMANTIC_KIND_OPTIONS = ["all", ...EMBEDDING_KINDS] as const;

/** 分段控件回传 string; "all" 与未知值均视为缺省 (封面与剧照都参与). */
function toEmbeddingKind(value: string): EmbeddingKind | undefined {
  return EMBEDDING_KINDS.find((kind) => kind === value);
}

export const Route = createFileRoute("/meta/")({
  validateSearch: metaSearchSchema.transform(normalizeMetadataMatchAny),
  search: { middlewares: [stripSearchParams({ view: "grid", page: 1 })] },
  component: MetaIndexRoute, // (fork)
});

/** (fork) 「系列」页签是另一页 (`components/library-shelf/`), 影片页签仍是下面的片库页. */
function MetaIndexRoute() {
  const tab = Route.useSearch({ select: (search) => search.tab });
  return tab === "series" ? <LibrarySeriesPage /> : <MetaIndexPage />;
}

function parseHasFiles(value: "true" | "false" | undefined): HasFilesFilter {
  if (value === "true") return true;
  if (value === "false") return false;
  return null;
}

function triToSearch(value: HasFilesFilter): "true" | "false" | undefined {
  if (value === true) return "true";
  if (value === false) return "false";
  return undefined;
}

function MetaIndexPage() {
  const { t } = useTranslation(["metadata", "common", "savedQueries"]);
  const search = Route.useSearch();
  const semanticMode = search.semantic === 1;
  const semanticQuery = semanticMode && search.q ? search.q : undefined;
  const semanticActive = semanticQuery != null;
  const navigate = Route.useNavigate();
  const listLimit = useUIStore((s) => s.pageSizes.metaList);
  const narrowViewport = useNarrowViewport("md");

  const hasFiles = parseHasFiles(search.has_files);
  const vr = parseHasFiles(search.vr);
  const discarded = parseHasFiles(search.discarded);
  const libraryIds = search.library_id ?? [];
  const { data: librariesData } = useQuery(listLibrariesOptions());
  const libraries = librariesData?.items ?? [];
  const libraryNameById = new Map(libraries.map((library) => [library.id, library.name]));
  const filePhase: FilePhaseFilters = {
    has_subtitle: parseHasFiles(search.has_subtitle),
    uncensored: parseHasFiles(search.uncensored),
    mosaic: search.mosaic ?? null,
    definition: search.definition ?? null,
    content_type: search.content_type ?? null,
  };
  // 切到「缺指定项」但还没勾选任何项时地址上没有可据以判断的参数, 模式暂存在本地.
  const [itemsModePending, setItemsModePending] = useState(false);
  const completenessMode: CompletenessMode =
    search.missing != null || itemsModePending
      ? "items"
      : search.missing_required != null
        ? "required"
        : search.required_source_none != null
          ? "sourceNone"
          : "any";
  const completeness: CompletenessFilter = {
    mode: completenessMode,
    items: search.missing ?? [],
    unscrapedOnly: search.missing_unscraped != null,
  };
  const performerFlag: PerformerFlagFilters = {
    level: search.performer_flag ?? null,
    category: search.performer_category ?? null,
  };
  // (fork) 合集识别的筛选
  const compilation: CompilationFilters = {
    kind: search.compilation_kind ?? null,
    presence: search.compilation_presence ?? null,
    level: search.compilation_level ?? null,
  };
  const performerFlagActive = performerFlag.level !== null || performerFlag.category !== null;
  const plotTranslation = search.plot_translation ?? null;
  const completenessActive =
    completenessMode === "required" ||
    completenessMode === "sourceNone" ||
    (completenessMode === "items" && completeness.items.length > 0);
  const phaseActive =
    filePhase.has_subtitle !== null ||
    filePhase.uncensored !== null ||
    filePhase.mosaic != null ||
    filePhase.definition != null ||
    filePhase.content_type != null;
  // 选中随机而地址上没有种子时补一个: 只替换地址, 不产生历史记录, 后退不会卡在两次补种之间.
  useEffect(() => {
    if (search.sort_by !== "random" || search.seed != null) return;
    void navigate({ search: (prev) => ({ ...prev, seed: newRandomSeed() }), replace: true });
  }, [search.sort_by, search.seed, navigate]);

  const [searchInput, setSearchInput] = useResettingState(() => search.q ?? "", search.q);
  // (fork) 筛选抽屉进页面默认关闭, 不跨页面 / 刷新保留.
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(debounceRef.current), []);

  const filters: FacetFilters = {
    actor_id: search.actor_id,
    director_id: search.director_id,
    tag_id: search.tag_id,
    studio_id: search.studio_id,
    publisher_id: search.publisher_id,
    series_id: search.series_id,
    user_tag_id: search.user_tag_id,
  };

  const filterParams = {
    library_id: libraryIds.length > 0 ? libraryIds : undefined,
    has_files: hasFiles === null ? undefined : hasFiles,
    vr: vr === null ? undefined : vr,
    discarded: discarded === null ? undefined : discarded,
    has_subtitle: filePhase.has_subtitle === null ? undefined : filePhase.has_subtitle,
    uncensored: filePhase.uncensored === null ? undefined : filePhase.uncensored,
    mosaic: filePhase.mosaic ?? undefined,
    definition: filePhase.definition ?? undefined,
    content_type: filePhase.content_type ?? undefined,
    missing: completenessMode === "items" ? search.missing : undefined,
    missing_required: completenessMode === "required" ? true : undefined,
    required_source_none: completenessMode === "sourceNone" ? true : undefined,
    missing_unscraped:
      completenessMode === "items" && completenessActive && completeness.unscrapedOnly
        ? true
        : undefined,
    performer_flag: performerFlag.level ?? undefined,
    performer_category: performerFlag.category ? [performerFlag.category] : undefined,
    compilation_kind: compilation.kind ? [compilation.kind] : undefined, // (fork)
    compilation_presence: compilation.presence ?? undefined, // (fork)
    compilation_level: compilation.level ?? undefined, // (fork)
    plot_translation: plotTranslation ?? undefined,
    favorite: search.favorite, // (fork) 收藏按钮
    processing_hold: search.processing_hold != null ? true : undefined, // (fork) 暂停处理
    ...filters,
    match_any: search.match_any,
    ...(search.saved_query_id != null ? { saved_query_id: search.saved_query_id } : {}),
  };

  const semanticParams: NonNullable<ListMetadataData["query"]> =
    semanticQuery != null
      ? { semantic_query: semanticQuery, semantic_kind: search.kind ?? "all" }
      : {};

  // 随机排序必须有种子: 缺省时现场抽一个并写回地址, 否则翻页会换顺序.
  const randomSeed = search.sort_by === "random" ? (search.seed ?? null) : null;
  const listQueryParams = {
    search: semanticActive ? undefined : search.q || undefined,
    sort_by: semanticActive ? undefined : search.sort_by,
    order: semanticActive ? undefined : search.order,
    ...(randomSeed != null ? { seed: randomSeed } : {}),
    ...semanticParams,
    ...filterParams,
  };

  // 可见集合的标识: 由列表请求本身派生, 新增筛选项时不必记得同步这里.
  const selectionScope = JSON.stringify(listQueryParams);

  const isList = search.view === "list";
  const { data: semanticStatus, refetch: refetchSemanticStatus } =
    useQuery(semanticStatusOptions());
  const semanticAvailable = semanticStatus?.available === true;

  // 进入语义模式时重新获取: 索引任务可能刚在别处完成, 缓存的状态会过期.
  useEffect(() => {
    if (semanticMode) void refetchSemanticStatus();
  }, [semanticMode, refetchSemanticStatus]);

  const semanticNotice =
    !semanticActive || semanticStatus == null
      ? null
      : !semanticStatus.enabled
        ? t("semantic.disabled")
        : !semanticStatus.search_ready
          ? t("semantic.modelMissing", {
              size: Math.round((semanticStatus.download_size ?? 0) / 1024 / 1024),
            })
          : !semanticStatus.has_embeddings
            ? t("semantic.noEmbeddings")
            : null;
  // 语义状态未返回或不可检索时不发送列表请求, 避免先按普通排序渲染一屏.
  // 随机排序尚无种子时先不发请求: 否则首次进入与切换排序会各发一次注定 422 的请求.
  const seedReady = search.sort_by !== "random" || search.seed != null;
  const listEnabled =
    seedReady && (!semanticActive || (semanticStatus != null && semanticNotice == null));

  const gridQuery = useInfiniteQuery({
    ...listMetadataInfiniteOptions({
      query: {
        ...listQueryParams,
        limit: CHUNK,
      },
    }),
    initialPageParam: 0,
    getNextPageParam: nextOffsetPageParam,
    gcTime: BROWSE_GC_TIME,
    enabled: !isList && listEnabled,
  });

  const listOffset = (search.page - 1) * listLimit;
  const listQuery = useQuery({
    ...listMetadataOptions({
      query: {
        ...listQueryParams,
        offset: listOffset,
        limit: listLimit,
      },
    }),
    enabled: isList && listEnabled,
  });

  const gridItems = useMemo(() => flattenUniquePages(gridQuery.data?.pages), [gridQuery.data]);
  // 网格的多选 (表格视图自带多选, 见 MetaTable); 筛选条件变了就清空, 免得对屏幕外的影片批量操作.
  const gridSelection = useFilmSelection(selectionScope); // (fork)
  const posterSelection = usePosterSelection(gridSelection, gridItems); // (fork)
  const total = isList ? (listQuery.data?.total ?? 0) : (gridQuery.data?.pages[0]?.total ?? 0);
  const semanticHits = useMemo(() => {
    const map = new Map<number, SemanticHitInfo>();
    if (!semanticActive) return map;
    if (isList) {
      for (const hit of listQuery.data?.semantic_hits ?? []) map.set(hit.id, hit);
    } else {
      for (const page of gridQuery.data?.pages ?? []) {
        for (const hit of page.semantic_hits ?? []) map.set(hit.id, hit);
      }
    }
    return map;
  }, [semanticActive, isList, listQuery.data, gridQuery.data]);

  function handleSearchChange(v: string) {
    setSearchInput(v);
    if (semanticMode) return;
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      debounceRef.current = undefined;
      void navigate({ search: (prev) => ({ ...prev, q: v || undefined, page: 1 }) });
    }, 300);
  }

  function submitSearch() {
    clearTimeout(debounceRef.current);
    const value = searchInput.trim();
    void navigate({ search: (prev) => ({ ...prev, q: value || undefined, page: 1 }) });
  }

  function clearKeyword() {
    clearTimeout(debounceRef.current);
    setSearchInput("");
    void navigate({ search: (prev) => ({ ...prev, q: undefined, page: 1 }) });
  }

  function clearFilters() {
    clearTimeout(debounceRef.current);
    setSearchInput("");
    void navigate({ search: clearMetadataBrowseFilters });
  }

  function toggleSemantic() {
    // 切换搜索方式时清空输入, 避免将关键词作为画面描述提交, 或反向提交.
    clearTimeout(debounceRef.current);
    setSearchInput("");
    void navigate({
      search: (prev) => ({
        ...prev,
        q: undefined,
        semantic: semanticMode ? undefined : 1,
        kind: undefined,
        page: 1,
      }),
    });
  }

  function setFacetIds(kind: FacetKind, ids: number[]) {
    void navigate({
      search: (prev) =>
        normalizeMetadataMatchAny({
          ...prev,
          [FACET_FILTER_PARAM[kind]]: ids.length > 0 ? ids : undefined,
          page: 1,
        }),
    });
  }

  function clearFacet(kind: FacetKind, id: number) {
    void navigate({
      search: (prev) =>
        normalizeMetadataMatchAny({ ...prev, ...removeFacetId(prev, kind, id), page: 1 }),
    });
  }

  function setFacetMatch(kind: MetadataMatchGroup, matchAny: boolean) {
    void navigate({
      search: (prev) => {
        const next = (prev.match_any ?? []).filter((item) => item !== kind);
        if (matchAny) next.push(kind);
        return normalizeMetadataMatchAny({ ...prev, match_any: next, page: 1 });
      },
    });
  }

  function setHasFilesFilter(value: HasFilesFilter) {
    void navigate({
      search: (prev) => ({
        ...prev,
        has_files: triToSearch(value),
        page: 1,
      }),
    });
  }

  function setLibraryFilter(ids: number[]) {
    void navigate({
      search: (prev) => ({
        ...prev,
        library_id: ids.length > 0 ? ids : undefined,
        page: 1,
      }),
    });
  }

  function setDiscardedFilter(value: HasFilesFilter) {
    void navigate({
      search: (prev) => ({
        ...prev,
        discarded: triToSearch(value),
        page: 1,
      }),
    });
  }

  function setVrFilter(value: HasFilesFilter) {
    void navigate({
      search: (prev) => ({
        ...prev,
        vr: triToSearch(value),
        page: 1,
      }),
    });
  }

  function setFilePhaseFilter(value: FilePhaseFilters) {
    void navigate({
      search: (prev) => ({
        ...prev,
        has_subtitle: triToSearch(value.has_subtitle),
        uncensored: triToSearch(value.uncensored),
        mosaic: value.mosaic ?? undefined,
        definition: value.definition ?? undefined,
        content_type: value.content_type ?? undefined,
        page: 1,
      }),
    });
  }

  function setPerformerFlagFilter(value: PerformerFlagFilters) {
    void navigate({
      search: (prev) => ({
        ...prev,
        performer_flag: value.level ?? undefined,
        performer_category: value.category ?? undefined,
        page: 1,
      }),
    });
  }

  // (fork)
  function setCompilationFilter(value: CompilationFilters) {
    void navigate({
      search: (prev) => ({
        ...prev,
        compilation_kind: value.kind ?? undefined,
        compilation_presence: value.presence ?? undefined,
        compilation_level: value.level ?? undefined,
        page: 1,
      }),
    });
  }

  /** 当前筛选范围内的全部影片 id (分页取回, 供「补译当前筛选」用). */
  async function listFilteredIds(): Promise<number[]> {
    const ids: number[] = [];
    for (let offset = 0; offset < FILTERED_IDS_LIMIT; offset += 200) {
      const page = await listMetadata({
        query: { ...listQueryParams, limit: 200, offset },
        throwOnError: true,
      });
      ids.push(...page.data.items.map((item) => item.id));
      if (ids.length >= page.data.total || page.data.items.length === 0) break;
    }
    if (ids.length < total)
      throw new Error(t("retranslate.tooMany", { limit: FILTERED_IDS_LIMIT }));
    return ids;
  }

  function setPlotTranslationFilter(value: PlotTranslationState | null) {
    void navigate({
      search: (prev) => ({ ...prev, plot_translation: value ?? undefined, page: 1 }),
    });
  }

  function setCompletenessFilter(value: CompletenessFilter) {
    setItemsModePending(value.mode === "items");
    void navigate({
      search: (prev) => ({
        ...prev,
        missing: value.mode === "items" && value.items.length > 0 ? value.items : undefined,
        missing_required: value.mode === "required" ? "true" : undefined,
        required_source_none: value.mode === "sourceNone" ? "true" : undefined,
        missing_unscraped: value.mode === "items" && value.unscrapedOnly ? "true" : undefined,
        page: 1,
      }),
    });
  }

  function handleSort(field: MetadataSortField) {
    void navigate({
      search: (prev) => {
        if ((prev.sort_by ?? "updated_at") === field) {
          const nextOrder = (prev.order ?? "desc") === "asc" ? "desc" : "asc";
          return { ...prev, sort_by: field, order: nextOrder, page: 1 };
        }
        return { ...prev, sort_by: field, order: "desc", page: 1 };
      },
    });
  }

  const activeKinds = FACET_KINDS.filter((kind) => facetIdsOf(filters, kind).length > 0);
  const hasActiveFilters =
    activeKinds.length > 0 ||
    hasFiles !== null ||
    vr !== null ||
    discarded !== null ||
    phaseActive ||
    completenessActive ||
    performerFlagActive ||
    isCompilationFilterActive(compilation) || // (fork)
    plotTranslation !== null ||
    search.processing_hold != null ||
    libraryIds.length > 0 ||
    search.saved_query_id != null ||
    search.kind != null ||
    Boolean(search.q || searchInput);

  return (
    <BrowsePageShell
      fill={isList}
      onClearFilters={hasActiveFilters ? clearFilters : undefined}
      // 搜索槽内另有语义切换按钮, 放宽到 560, 使输入框宽度接近其他页面的 480
      searchMaxWidth={560}
      title={<Title order={2}>{t("common:nav.meta")}</Title>}
      actions={
        <Group gap="xs" wrap="nowrap">
          {search.view !== "list" && <CoverMarksLink /> /* (fork) */}
          <ListDefaultActions update={{ key: "meta", value: metaListDefaults(search) }} />
        </Group>
      }
      viewSwitch={
        // (fork) 视图切换右边是收藏按钮
        <Group gap={narrowViewport ? "xs" : "sm"} wrap={narrowViewport ? "wrap" : "nowrap"}>
          <EnumToggle
            options={VIEW_OPTIONS}
            value={search.view}
            getLabel={(v) => (v === "list" ? t("view.list") : t("view.grid"))}
            onChange={(v) =>
              void navigate({
                search: (prev) => ({
                  ...prev,
                  view: v,
                  page: 1,
                }),
              })
            }
          />
          <Button
            variant={search.processing_hold != null ? "light" : "default"}
            color={search.processing_hold != null ? "yellow" : undefined}
            aria-pressed={search.processing_hold != null}
            leftSection={<IconPlayerPause size={16} />}
            onClick={() =>
              void navigate({
                search: (prev) => ({
                  ...prev,
                  processing_hold: prev.processing_hold != null ? undefined : "true",
                  page: 1,
                }),
              })
            }
          >
            {t("hold.title")}
          </Button>
          <FavoriteToggle
            active={search.favorite === true}
            onChange={(next) =>
              void navigate({
                search: (prev) => ({ ...prev, favorite: next ? true : undefined, page: 1 }),
              })
            }
          />
        </Group>
      }
      tabs={<LibraryTabs active="movies" />} // (fork)
      summary={
        <Text size="sm" c="dimmed">
          {t("common:pagination.totalItems", { count: total })}
        </Text>
      }
      search={
        <Group gap="xs" wrap="nowrap" w="100%">
          <div
            className={
              semanticMode
                ? `${classes.searchBox} ${classes.flowRing} ${classes.semanticInput}`
                : classes.searchBox
            }
          >
            <TextInput
              value={searchInput}
              onChange={(e) => handleSearchChange(e.currentTarget.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") submitSearch();
              }}
              placeholder={semanticMode ? t("semantic.placeholder") : t("search.placeholder")}
              leftSection={
                semanticMode ? (
                  <span className={classes.glowIcon}>
                    <IconSparkles size={16} />
                  </span>
                ) : (
                  <IconSearch size={16} />
                )
              }
              rightSection={
                semanticMode ? (
                  <HintedActionIcon
                    variant="subtle"
                    color="gray"
                    label={t("semantic.submit")}
                    disabled={searchInput.trim().length === 0}
                    onClick={submitSearch}
                  >
                    <IconArrowRight size={16} />
                  </HintedActionIcon>
                ) : undefined
              }
              rightSectionPointerEvents="all"
            />
          </div>
          {semanticMode ? (
            <Button
              variant="default"
              leftSection={<IconArrowLeft size={16} />}
              onClick={toggleSemantic}
            >
              {t("semantic.back")}
            </Button>
          ) : semanticAvailable ? (
            <Button
              variant="default"
              className={classes.semanticToggle}
              leftSection={
                <span className={classes.glowIcon}>
                  <IconSparkles size={16} />
                </span>
              }
              onClick={toggleSemantic}
            >
              <span className={classes.gradientText}>{t("semantic.toggle")}</span>
            </Button>
          ) : null}
        </Group>
      }
      extras={
        <>
          {/* 窄屏的筛选在底部面板里常驻展开, 该开关只在宽屏有意义. */}
          {narrowViewport ? null : (
            <HintedActionIcon
              variant={advancedOpen || hasFiles !== null || vr !== null ? "filled" : "default"}
              size={36}
              aria-expanded={advancedOpen}
              onClick={() => setAdvancedOpen((open) => !open)}
              label={t("search.advanced")}
            >
              <IconFilter size={16} />
            </HintedActionIcon>
          )}
          {!isList && <FilmSelectToggle selection={gridSelection} />}
          {search.sort_by === "random" && !semanticMode && (
            <HintedActionIcon
              variant="default"
              size={36}
              onClick={() =>
                void navigate({
                  search: (prev) => ({ ...prev, seed: newRandomSeed(), page: 1 }),
                })
              }
              label={t("view.reshuffle")}
            >
              <IconRefresh size={16} />
            </HintedActionIcon>
          )}
          {semanticMode && (
            <EnumToggle
              options={SEMANTIC_KIND_OPTIONS}
              value={search.kind ?? "all"}
              getLabel={(value) => t(`semantic.kinds.${value}`)}
              onChange={(v) =>
                void navigate({
                  search: (prev) => ({ ...prev, kind: toEmbeddingKind(v), page: 1 }),
                })
              }
            />
          )}
          {!isList && !semanticMode && (
            <SortMenu
              options={METADATA_SORT_OPTIONS.map((option) => ({
                value: option.value,
                label: t(option.labelKey),
              }))}
              sortBy={search.sort_by}
              order={search.order}
              defaultSortBy="updated_at"
              defaultOrder="desc"
              unorderedValues={UNORDERED_SORT_FIELDS}
              onChange={(sort_by, order) =>
                void navigate({
                  search: (prev) => ({
                    ...prev,
                    sort_by,
                    order,
                    // 换到随机时立即给种子, 免得地址先到服务端再被补种改写.
                    seed: sort_by === "random" ? newRandomSeed() : undefined,
                    page: 1,
                  }),
                })
              }
            />
          )}
        </>
      }
      pageSize={
        isList ? (
          <PageSizeSelect
            sizeKey="metaList"
            onChanged={() => void navigate({ search: (prev) => ({ ...prev, page: 1 }) })}
          />
        ) : undefined
      }
      filterOpened={advancedOpen}
      onFilterOpenedChange={setAdvancedOpen}
      filterPanel={
        <FacetFilterControls
          opened
          filters={filters}
          matchAny={search.match_any}
          onMatchChange={setFacetMatch}
          libraryIds={libraryIds}
          libraries={libraries}
          onLibrariesChange={setLibraryFilter}
          onFacetChange={setFacetIds}
          hasFiles={hasFiles}
          onHasFilesChange={setHasFilesFilter}
          vr={vr}
          onVrChange={setVrFilter}
          discarded={discarded}
          onDiscardedChange={setDiscardedFilter}
          filePhase={filePhase}
          onFilePhaseChange={setFilePhaseFilter}
          completeness={completeness}
          onCompletenessChange={setCompletenessFilter}
          performerFlag={performerFlag}
          onPerformerFlagChange={setPerformerFlagFilter}
          compilation={
            <CompilationFilterSection value={compilation} onChange={setCompilationFilter} />
          } // (fork)
          plotTranslation={plotTranslation}
          onPlotTranslationChange={setPlotTranslationFilter}
        />
      }
    >
      <ProcessingHoldImportError />
      {hasActiveFilters && (
        <BrowseFilterSummary onClear={clearFilters}>
          {search.q && (
            <BrowseFilterChip
              color="gray"
              label={`${semanticMode ? t("semantic.toggle") : t("search.keyword")}: ${search.q}`}
              onRemove={clearKeyword}
            />
          )}
          {search.kind != null && (
            <BrowseFilterChip
              color="blue"
              label={`${t("search.imageSource")}: ${t(`semantic.kinds.${search.kind}`)}`}
              onRemove={() =>
                void navigate({ search: (prev) => ({ ...prev, kind: undefined, page: 1 }) })
              }
            />
          )}
          {search.saved_query_id != null && (
            <BrowseFilterChip
              color="violet"
              label={`${t("common:nav.savedQueries")}: #${search.saved_query_id}`}
              href={`/saved-queries/${search.saved_query_id}`}
              linkLabel={t("savedQueries:openData")}
              onRemove={() =>
                void navigate({
                  search: (prev) => ({ ...prev, saved_query_id: undefined, page: 1 }),
                })
              }
            />
          )}
          {activeKinds.map((kind) => {
            const ids = facetIdsOf(filters, kind);
            const title = t(`browse.kinds.${kind}`);
            const mode =
              ids.length > 1 && isMetadataMatchKind(kind)
                ? search.match_any?.includes(kind)
                  ? "any"
                  : "all"
                : undefined;
            return (
              <BrowseAppliedFacetGroup
                key={kind}
                kind={kind}
                ids={ids}
                label={title}
                match={mode}
                onRemove={(id) => clearFacet(kind, id)}
                onRemoveAll={() => setFacetIds(kind, [])}
              />
            );
          })}
          {libraryIds.length > 0 && (
            <BrowseFilterGroup
              color="teal"
              label={t("search.library")}
              preview={libraryNameById.get(libraryIds[0]) ?? "#" + libraryIds[0]}
              count={libraryIds.length}
              onRemove={() => setLibraryFilter([])}
            >
              {libraryIds.map((id) => (
                <BrowseFilterChip
                  key={id}
                  color="teal"
                  label={libraryNameById.get(id) ?? `#${id}`}
                  onRemove={() =>
                    setLibraryFilter(libraryIds.filter((selectedId) => selectedId !== id))
                  }
                />
              ))}
            </BrowseFilterGroup>
          )}
          {hasFiles !== null && (
            <BrowseFilterChip
              color="teal"
              label={`${t("search.hasFiles")}: ${hasFiles ? t("search.hasFilesYes") : t("search.hasFilesNo")}`}
              onRemove={() => setHasFilesFilter(null)}
            />
          )}
          {vr !== null && (
            <BrowseFilterChip
              color="blue"
              label={`${t("search.vr")}: ${vr ? t("search.yes") : t("search.no")}`}
              onRemove={() => setVrFilter(null)}
            />
          )}
          {discarded !== null && (
            <BrowseFilterChip
              color="yellow"
              label={t(discarded ? "search.discardedOnly" : "search.discardedExclude")}
              onRemove={() => setDiscardedFilter(null)}
            />
          )}
          {filePhase.has_subtitle !== null && (
            <BrowseFilterChip
              color="teal"
              label={`${t("search.hasSubtitle")}: ${filePhase.has_subtitle ? t("search.yes") : t("search.no")}`}
              onRemove={() => setFilePhaseFilter({ ...filePhase, has_subtitle: null })}
            />
          )}
          {filePhase.uncensored !== null && (
            <BrowseFilterChip
              color="red"
              label={`${t("search.uncensored")}: ${filePhase.uncensored ? t("search.yes") : t("search.no")}`}
              onRemove={() => setFilePhaseFilter({ ...filePhase, uncensored: null })}
            />
          )}
          {filePhase.mosaic != null && (
            <BrowseFilterChip
              color="yellow"
              label={`${t("search.mosaic")}: ${t(`search.mosaics.${filePhase.mosaic}`)}`}
              onRemove={() => setFilePhaseFilter({ ...filePhase, mosaic: null })}
            />
          )}
          {filePhase.definition != null && (
            <BrowseFilterChip
              color="blue"
              label={`${t("search.definition")}: ${filePhase.definition}`}
              onRemove={() => setFilePhaseFilter({ ...filePhase, definition: null })}
            />
          )}
          {filePhase.content_type != null && (
            <BrowseFilterChip
              color="grape"
              label={`${t("search.contentType")}: ${t(`search.contentTypes.${filePhase.content_type}`)}`}
              onRemove={() => setFilePhaseFilter({ ...filePhase, content_type: null })}
            />
          )}
          {performerFlagActive && (
            <BrowseFilterChip
              color="yellow"
              label={`${t("search.performerFlag")}: ${[
                performerFlag.level === null
                  ? null
                  : performerFlag.level === "any"
                    ? t("search.performerFlagAny")
                    : t(`search.performerFlagLevels.${performerFlag.level}`),
                performerFlag.category === null
                  ? null
                  : t(`performerFlag.categories.${performerFlag.category}`),
              ]
                .filter((part) => part !== null)
                .join(" / ")}`}
              onRemove={() => setPerformerFlagFilter({ level: null, category: null })}
            />
          )}
          <CompilationFilterChip
            value={compilation}
            onClear={() => setCompilationFilter(NO_COMPILATION_FILTER)}
          />
          {plotTranslation !== null && (
            <BrowseFilterChip
              color={toneColor("progress")}
              label={`${t("search.plotTranslation")}: ${t(`search.plotTranslations.${plotTranslation}`)}`}
              onRemove={() => setPlotTranslationFilter(null)}
            />
          )}
          {completenessActive && (
            <BrowseFilterChip
              color="yellow"
              label={`${t("completeness.section")}: ${
                completenessMode !== "items"
                  ? t(`completeness.modes.${completenessMode}`)
                  : completeness.items.map((item) => t(`completeness.items.${item}`)).join(" / ")
              }${completenessMode === "items" && completeness.unscrapedOnly ? ` (${t("completeness.unscrapedOnly")})` : ""}`}
              onRemove={() => setCompletenessFilter({ ...completeness, mode: "any" })}
            />
          )}
        </BrowseFilterSummary>
      )}

      {plotTranslation === "untranslated" && total > 0 && !semanticActive && (
        <Group>
          <RetranslatePlotButton
            label={t("retranslate.filtered", { count: total })}
            resolveIds={listFilteredIds}
          />
        </Group>
      )}

      {discarded === true && !semanticActive && (
        <Group>
          <DeleteAllDiscardedDataButton />
        </Group>
      )}

      {semanticNotice != null ? (
        <Alert color="blue" title={t("semantic.unavailableTitle")} maw={720} mx="auto" w="100%">
          {semanticNotice}
        </Alert>
      ) : isList ? (
        <MetaTable
          selectionScope={selectionScope}
          items={listQuery.data?.items ?? []}
          isLoading={!seedReady || listQuery.isLoading}
          total={total}
          page={search.page}
          sortBy={search.sort_by}
          order={search.order}
          onPageChange={(page, options) =>
            void navigate({ search: (prev) => ({ ...prev, page }), ...options })
          }
          onSort={handleSort}
        />
      ) : (
        <>
          <FilmSelectionBar selection={gridSelection} loaded={gridItems} />
          <PosterGrid
            layout="adaptive"
            selection={posterSelection}
            items={gridItems}
            loading={!seedReady || (gridQuery.isLoading && gridItems.length === 0)}
            emptyMessage={search.favorite ? t("libraryShelf.noFavoriteMovies") : t("empty")} // (fork)
            imageUrlOf={(item) => {
              const hit = semanticHits.get(item.id);
              return hit?.kind === "still" ? hit.resource_url : undefined;
            }}
            imageRatioOf={(item) =>
              semanticHits.get(item.id)?.kind === "still" ? 16 / 9 : undefined
            }
          />
          {gridItems.length > 0 && (
            <InfiniteScrollSentinel
              hasNextPage={Boolean(gridQuery.hasNextPage)}
              isFetchingNextPage={gridQuery.isFetchingNextPage}
              fetchNextPage={() => void gridQuery.fetchNextPage()}
              prefetchMargin={GRID_PREFETCH_MARGIN}
              loadedCount={gridItems.length}
              loadedLabel={t("common:pagination.loadedOfTotal", {
                loaded: gridItems.length,
                total,
              })}
            />
          )}
        </>
      )}
    </BrowsePageShell>
  );
}
