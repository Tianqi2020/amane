import { Badge, Button, Drawer, Group, Text, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconFilter, IconPlus, IconRefresh, IconSearch, IconX } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  createFeedMutation,
  listAllFeedItemsQueryKey,
  listFeedsOptions,
  listFeedsQueryKey,
  updateFeedMutation,
} from "@/client/@tanstack/react-query.gen";
import type { FeedResponse } from "@/client/types.gen";
import { BrowsePageShell } from "@/components/common/browse-page-shell";
import { FormModal } from "@/components/common/form-modal";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { PageSizeSelect } from "@/components/common/page-size-select";
import {
  emptyFeedForm,
  FeedFormFields,
  feedFormCanSubmit,
  feedFormFromResponse,
  feedFormToBody,
  type FeedFormState,
} from "@/components/feeds/feed-form";
import { FeedSourceFilterControls } from "@/components/feeds/feed-source-filters";
import { FeedSourcesTable } from "@/components/feeds/feed-sources-table";
import { OpmlImportButton } from "@/components/feeds/opml-import";
import { JavlibrarySyncPanel } from "@/components/javlibrary-sync/javlibrary-sync-panel";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { useResettingState } from "@/hooks/use-resetting-state";
import { extractErrorMessage } from "@/lib/api-error";
import { SORT_ORDERS } from "@/lib/exhaustive-maps";
import {
  FEED_SOURCE_SORT_FIELDS,
  FEED_SOURCE_TRI_FILTERS,
  type FeedSourceFilters,
  type FeedSourceSortField,
  filterFeedSources,
  hasActiveFeedSourceFilters,
  sortFeedSources,
  uniqueFeedGroups,
} from "@/lib/feeds/groups";
import { useUIStore } from "@/stores/ui";

const EMPTY_FEEDS: FeedResponse[] = [];

const sourcesSearchSchema = z.object({
  q: z.string().optional(),
  feed: z.coerce.number().int().positive().optional(),
  enabled: z.enum(FEED_SOURCE_TRI_FILTERS).optional(),
  auto_enqueue: z.enum(FEED_SOURCE_TRI_FILTERS).optional(),
  sort_by: z.enum(FEED_SOURCE_SORT_FIELDS).catch("group").default("group"),
  order: z.enum(SORT_ORDERS).catch("asc").default("asc"),
  page: z.coerce.number().int().min(1).catch(1).default(1),
  /** (fork, R-110) 打开右侧的 JavLibrary 同步. */
  panel: z.enum(["javlibrary"]).optional().catch(undefined),
});

export const Route = createFileRoute("/feeds/sources")({
  validateSearch: sourcesSearchSchema,
  search: { middlewares: [stripSearchParams({ page: 1, sort_by: "group", order: "asc" })] },
  component: FeedSourcesPage,
});

function ActiveFilterChip({ label, onClear }: { label: string; onClear: () => void }) {
  const { t } = useTranslation("common");
  return (
    <Group gap={4} wrap="nowrap">
      <Badge variant="outline">{label}</Badge>
      <HintedActionIcon
        label={t("actions.clear")}
        size="sm"
        variant="subtle"
        color="gray"
        onClick={onClear}
      >
        <IconX size={14} />
      </HintedActionIcon>
    </Group>
  );
}

function FeedSourcesPage() {
  const { t } = useTranslation(["feeds", "common"]);
  const queryClient = useQueryClient();
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const { data, isLoading } = useQuery(listFeedsOptions());
  const feeds = data?.items ?? EMPTY_FEEDS;
  const groupOptions = useMemo(() => uniqueFeedGroups(feeds), [feeds]);
  const limit = useUIStore((s) => s.pageSizes.feedSources);
  const [searchInput, setSearchInput] = useResettingState(() => search.q ?? "", search.q);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const locatedKeyRef = useRef("");
  const [createOpen, setCreateOpen] = useState(false);
  const [createForm, setCreateForm] = useState<FeedFormState>(emptyFeedForm);
  const [editing, setEditing] = useState<FeedResponse | null>(null);
  const [editForm, setEditForm] = useState<FeedFormState>(emptyFeedForm);

  const filters: FeedSourceFilters = {
    enabled: search.enabled,
    auto_enqueue: search.auto_enqueue,
  };
  const hasFilters = hasActiveFeedSourceFilters(filters);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const narrowViewport = useNarrowViewport("md");

  const filtered = useMemo(() => {
    const matched = filterFeedSources(feeds, search.q ?? "", {
      enabled: search.enabled,
      auto_enqueue: search.auto_enqueue,
    });
    return sortFeedSources(matched, search.sort_by, search.order);
  }, [feeds, search.auto_enqueue, search.enabled, search.order, search.q, search.sort_by]);
  const total = filtered.length;
  const offset = (search.page - 1) * limit;
  const pageItems = filtered.slice(offset, offset + limit);
  // 可见集合的标识: 由筛选与排序派生, 变化时清空多选.
  const selectionScope = JSON.stringify({
    q: search.q ?? "",
    enabled: search.enabled ?? "",
    auto_enqueue: search.auto_enqueue ?? "",
    sort_by: search.sort_by,
    order: search.order,
  });
  const locateKey =
    search.feed == null
      ? ""
      : [
          search.feed,
          search.q ?? "",
          search.enabled ?? "",
          search.auto_enqueue ?? "",
          search.sort_by,
          search.order,
          String(limit),
        ].join(":");

  useEffect(() => {
    if (search.feed == null || isLoading) {
      if (search.feed == null) {
        locatedKeyRef.current = "";
      }
      return;
    }
    if (locatedKeyRef.current === locateKey) {
      return;
    }
    locatedKeyRef.current = locateKey;
    const index = filtered.findIndex((feed) => feed.id === search.feed);
    if (index < 0) {
      return;
    }
    const targetPage = Math.floor(index / limit) + 1;
    if (targetPage !== search.page) {
      void navigate({ search: (prev) => ({ ...prev, page: targetPage }) });
    }
  }, [filtered, isLoading, limit, locateKey, navigate, search.feed, search.page]);

  function openCreate(source?: FeedResponse) {
    setCreateForm(
      source == null
        ? emptyFeedForm()
        : {
            ...feedFormFromResponse(source),
            name: source.name ? t("common:copyName", { name: source.name }) : "",
          },
    );
    setCreateOpen(true);
  }

  function invalidate() {
    void queryClient.invalidateQueries({ queryKey: listFeedsQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listAllFeedItemsQueryKey() });
  }

  function patchSearch(
    patch: Partial<{
      q: string | undefined;
      feed: number | undefined;
      enabled: FeedSourceFilters["enabled"];
      auto_enqueue: FeedSourceFilters["auto_enqueue"];
      sort_by: FeedSourceSortField;
      order: "asc" | "desc";
      page: number;
      panel: "javlibrary" | undefined;
    }>,
    options?: { replace: boolean },
  ) {
    void navigate({ search: (prev) => ({ ...prev, ...patch }), ...options });
  }

  function handleSearchChange(value: string) {
    setSearchInput(value);
    if (debounceRef.current) {
      clearTimeout(debounceRef.current);
    }
    debounceRef.current = setTimeout(() => {
      patchSearch({
        q: value.trim() === "" ? undefined : value,
        feed: undefined,
        page: 1,
      });
    }, 300);
  }

  const createMutation = useMutation({
    ...createFeedMutation(),
    onSuccess: () => {
      notifications.show({ message: t("common:toast.feedCreated"), color: "teal" });
      setCreateOpen(false);
      setCreateForm(emptyFeedForm());
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const updateMutation = useMutation({
    ...updateFeedMutation(),
    onSuccess: () => {
      notifications.show({ message: t("common:toast.feedUpdated"), color: "teal" });
      setEditing(null);
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  return (
    <>
      <BrowsePageShell
        fill
        // (fork) 页名在 routes/feeds.tsx 的页头, 这里放计数.
        title={
          <Text size="sm" c="dimmed">
            {t("common:pagination.totalItems", { count: total })}
          </Text>
        }
        actions={
          <Group gap="sm">
            <OpmlImportButton
              existingUrls={new Set(feeds.map((feed) => feed.url))}
              groupOptions={groupOptions}
              onImported={invalidate}
            />
            {/* (fork, R-110) */}
            <Button
              variant="default"
              leftSection={<IconRefresh size={16} />}
              onClick={() => patchSearch({ panel: "javlibrary" })}
            >
              {t("javlibrarySync.title")}
            </Button>
          </Group>
        }
        primaryAction={
          <Button leftSection={<IconPlus size={16} />} onClick={() => openCreate()}>
            {t("newFeed")}
          </Button>
        }
        search={
          <TextInput
            value={searchInput}
            onChange={(event) => handleSearchChange(event.currentTarget.value)}
            placeholder={t("searchSources")}
            leftSection={<IconSearch size={16} />}
            w="100%"
          />
        }
        extras={
          /* 窄屏的筛选在底部面板里常驻展开, 该开关只在宽屏有意义. */
          narrowViewport ? null : (
            <HintedActionIcon
              variant={advancedOpen || hasFilters ? "filled" : "default"}
              size={36}
              onClick={() => setAdvancedOpen((open) => !open)}
              label={t("filter.title")}
            >
              <IconFilter size={16} />
            </HintedActionIcon>
          )
        }
        pageSize={
          <PageSizeSelect sizeKey="feedSources" onChanged={() => patchSearch({ page: 1 })} />
        }
        filterOpened={advancedOpen}
        onFilterOpenedChange={setAdvancedOpen}
        filterPanel={
          <FeedSourceFilterControls
            opened
            values={filters}
            onChange={(next) =>
              patchSearch({ enabled: next.enabled, auto_enqueue: next.auto_enqueue, page: 1 })
            }
          />
        }
      >
        {hasFilters && (
          <Group gap="xs">
            {filters.enabled != null && (
              <ActiveFilterChip
                label={`${t("fields.enabled")}: ${t(filters.enabled === "true" ? "filter.enabled" : "filter.disabled")}`}
                onClear={() => patchSearch({ enabled: undefined, page: 1 })}
              />
            )}
            {filters.auto_enqueue != null && (
              <ActiveFilterChip
                label={`${t("fields.autoEnqueue")}: ${t(filters.auto_enqueue === "true" ? "filter.autoEnqueue" : "filter.discoverOnly")}`}
                onClear={() => patchSearch({ auto_enqueue: undefined, page: 1 })}
              />
            )}
          </Group>
        )}

        {!isLoading && total === 0 ? (
          <Text c="dimmed" size="sm" ta="center" py="xl">
            {feeds.length === 0 ? t("empty") : t("sidebar.noMatches")}
          </Text>
        ) : (
          <FeedSourcesTable
            selectionScope={selectionScope}
            items={pageItems}
            isLoading={isLoading}
            total={total}
            page={search.page}
            sortBy={search.sort_by}
            order={search.order}
            onPageChange={(page, options) => patchSearch({ page }, options)}
            onSort={(field) => {
              if (search.sort_by === field) {
                patchSearch({ order: search.order === "asc" ? "desc" : "asc", page: 1 });
                return;
              }
              patchSearch({
                sort_by: field,
                order: field === "last_fetch" || field === "enabled" ? "desc" : "asc",
                page: 1,
              });
            }}
            highlightId={search.feed}
            onEdit={(feed) => {
              setEditing(feed);
              setEditForm(feedFormFromResponse(feed));
            }}
            onCopyConfig={openCreate}
          />
        )}
      </BrowsePageShell>

      {/* (fork, R-110) JavLibrary 同步放在订阅源里 */}
      <Drawer
        opened={search.panel === "javlibrary"}
        onClose={() => patchSearch({ panel: undefined })}
        position="right"
        size="xl"
        title={<Text fw={600}>{t("javlibrarySync.title")}</Text>}
      >
        {search.panel === "javlibrary" && <JavlibrarySyncPanel />}
      </Drawer>

      <FormModal
        opened={createOpen}
        onClose={() => setCreateOpen(false)}
        title={t("newFeed")}
        size="simple"
        submitting={createMutation.isPending}
        submitDisabled={!feedFormCanSubmit(createForm)}
        onSubmit={() => createMutation.mutate({ body: feedFormToBody(createForm) })}
      >
        <FeedFormFields form={createForm} onChange={setCreateForm} groupOptions={groupOptions} />
      </FormModal>

      <FormModal
        opened={editing != null}
        onClose={() => setEditing(null)}
        title={t("editFeed")}
        size="simple"
        submitting={updateMutation.isPending}
        submitDisabled={editing == null || !feedFormCanSubmit(editForm)}
        onSubmit={() => {
          if (editing == null) {
            return;
          }
          updateMutation.mutate({
            path: { feed_id: editing.id },
            body: feedFormToBody(editForm),
          });
        }}
      >
        <FeedFormFields form={editForm} onChange={setEditForm} groupOptions={groupOptions} />
      </FormModal>
    </>
  );
}
