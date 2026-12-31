import {
  Badge,
  Box,
  Button,
  Checkbox,
  Group,
  Stack,
  Table,
  Tabs,
  Text,
  Textarea,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import type { ParseKeys } from "i18next";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  getMetadataOptions,
  getPlaceholderReviewOptions,
  listNfoReviewsOptions,
  listNfoReviewsQueryKey,
  countUnresolvedQueryKey,
  listUnresolvedQueryKey,
  resolveNfoReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  MetadataField,
  NfoReviewChoice,
  NfoReviewItem,
  NfoReviewSortField,
  NfoReviewStatus,
} from "@/client/types.gen";
import { CountBadge } from "@/components/common/count-badge";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { PageHeader } from "@/components/common/page-header";
import { SortableTh } from "@/components/common/sortable-th";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import {
  FacetDedupReviews,
  useFacetDedupPendingCount,
} from "@/components/reviews/facet-dedup-reviews";
import { CostarReviews, useCostarPendingCount } from "@/components/reviews/costar-reviews";
import { DuplicateReviews, useDuplicatePendingCount } from "@/components/reviews/duplicate-reviews";
import { IdentityReviews, useIdentityPendingCount } from "@/components/reviews/identity-reviews";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { RetryAllButton, RetryToolbar } from "@/components/reviews/retry-toolbar";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { useReviewRetry } from "@/components/reviews/use-review-retry";
import { OutputsCard } from "@/components/data-usage/outputs-card"; // (fork)
import { PlaceholderReviewCard } from "@/components/data-usage/placeholder-review-card"; // (fork)
import {
  SeriesFolderReviews,
  useSeriesFolderPendingCount,
} from "@/components/reviews/series-folder-reviews";
import { UnmaskReviews, useUnmaskPendingCount } from "@/components/reviews/unmask-reviews";
import { ImageReviews, useImageReviewPendingCount } from "@/components/reviews/image-reviews";
import {
  UnresolvedReviews,
  useUnresolvedBlockedCount,
} from "@/components/reviews/unresolved-reviews";
import { useNfoPendingCount } from "@/components/reviews/use-nfo-pending-count";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { confirm } from "@/lib/confirm";
import { extractErrorMessage } from "@/lib/api-error";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { tabView } from "@/lib/last-view";
import { useUrlEnum, useUrlPage, useUrlSort } from "@/lib/url-state";
import { OriginLink } from "@/components/common/origin-link";
import classes from "./nfo-reviews.module.css";

/** (fork) 11 个分页按「要你定的是什么」归成 4 组; 组内按处理先后排. */
const TAB_GROUPS = [
  { key: "identity", tabs: ["identity", "duplicates", "series"] },
  { key: "fields", tabs: ["nfo", "unmask", "costars", "facetDedup"] },
  { key: "images", tabs: ["images", "placeholders"] },
  { key: "landing", tabs: ["unresolved", "outputs"] },
] as const;
type ReviewTab = (typeof TAB_GROUPS)[number]["tabs"][number];

const TABS = TAB_GROUPS.flatMap((group): readonly ReviewTab[] => group.tabs);

/** 有待办就挡着落盘的分页, 计数用警示色. */
const BLOCKING_TABS: ReadonlySet<ReviewTab> = new Set(["unresolved", "placeholders"]);

const nfoReviewsSearchSchema = z.object({
  tab: z.enum(TABS).catch("identity").default("identity"),
  /** 从「落盘前确认」跳来时要定位的审核条目 id (所在标签页的行 ``review-<标签>-<id>``). */
  focus: z.coerce.number().int().optional().catch(undefined),
  /** 只看这部片的审核条目 (影片 id): 待审多、目标条目不在第一页时用它定位; 审核页上可点掉. */
  film: z.coerce.number().int().optional().catch(undefined),
  /** (fork) 各审核标签页的状态 / 子视图与页码 (默认值不写进地址; 见 lib/url-state.ts). */
  status: z.string().optional().catch(undefined),
  view: z.string().optional().catch(undefined),
  page: z.coerce.number().int().min(1).optional().catch(undefined),
  /** (fork) 表头排序 (字段与方向); 默认顺序不写进地址. */
  sort: z.string().optional().catch(undefined),
  order: z.enum(["asc", "desc"]).optional().catch(undefined),
  /** (fork) 成果清单分页的明细: 展开开关、页码与排序 (问题明细 / 过期明细各一组). */
  problemOpen: z.coerce.number().int().optional().catch(undefined),
  staleOpen: z.coerce.number().int().optional().catch(undefined),
  problemPage: z.coerce.number().int().min(1).optional().catch(undefined),
  stalePage: z.coerce.number().int().min(1).optional().catch(undefined),
  problemSort: z.string().optional().catch(undefined),
  problemOrder: z.enum(["asc", "desc"]).optional().catch(undefined),
  staleSort: z.string().optional().catch(undefined),
  staleOrder: z.enum(["asc", "desc"]).optional().catch(undefined),
});

export const Route = createFileRoute("/nfo-reviews")({
  validateSearch: nfoReviewsSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "identity" })] },
  component: NfoReviewsPage,
});

/** (fork) 真的按影片筛的分页; 别的分页列的是全部, 不显示「只看某部影片」. */
const FILM_TABS: ReadonlySet<ReviewTab> = new Set(["nfo", "costars", "unmask", "images"]);

const PAGE_SIZE = 50;
const SORT_FIELDS = ["number", "field", "verdict"] as const satisfies readonly NfoReviewSortField[];
const STATUSES = [
  "pending",
  "llm",
  "manual",
  "superseded",
] as const satisfies readonly NfoReviewStatus[];

type NfoValue = NfoReviewItem["nfo_value"];
type FieldKind = "text" | "int" | "number" | "list";

const FIELD_KIND = exhaustiveRecord<MetadataField>()({
  title: "text",
  plot: "text",
  actors: "list",
  directors: "list",
  tags: "list",
  series: "text",
  release: "text",
  runtime: "int",
  publisher: "text",
  studio: "text",
  poster_urls: "list",
  thumb_urls: "list",
  trailer_urls: "list",
  extrafanart: "list",
  score: "number",
} as const satisfies Record<MetadataField, FieldKind>);

/** 仅这些字段可取并集. */
const UNION_FIELDS: ReadonlySet<MetadataField> = new Set<MetadataField>([
  "actors",
  "directors",
  "tags",
]);

const FIELD_I18N_KEY = exhaustiveRecord<MetadataField>()({
  title: "fields.title",
  plot: "fields.plot",
  actors: "fields.actors",
  directors: "fields.directors",
  tags: "fields.tags",
  series: "fields.series",
  release: "fields.release",
  runtime: "fields.runtime",
  publisher: "fields.publisher",
  studio: "fields.studio",
  poster_urls: "fields.poster_urls",
  thumb_urls: "fields.thumb_urls",
  trailer_urls: "fields.trailer_urls",
  extrafanart: "fields.extrafanart",
  score: "fields.score",
} as const satisfies Record<MetadataField, ParseKeys<"nfoReviews">>);

const CHOICE_I18N_KEY = exhaustiveRecord<NfoReviewChoice>()({
  nfo: "choice.nfo",
  online: "choice.online",
  union: "choice.union",
  custom: "choice.custom",
} as const satisfies Record<NfoReviewChoice, ParseKeys<"nfoReviews">>);

const STATUS_I18N_KEY = exhaustiveRecord<NfoReviewStatus>()({
  pending: "status.pending",
  llm: "status.llm",
  manual: "status.manual",
  superseded: "status.superseded",
} as const satisfies Record<NfoReviewStatus, ParseKeys<"nfoReviews">>);

const EMPTY_I18N_KEY = exhaustiveRecord<NfoReviewStatus>()({
  pending: "empty",
  llm: "emptyLlm",
  manual: "emptyManual",
  superseded: "emptySuperseded",
} as const satisfies Record<NfoReviewStatus, ParseKeys<"nfoReviews">>);

/** 解析自定义输入; 格式不符返回 undefined. 列表按行或逗号 (含全角) 拆分. */
function parseCustomValue(kind: FieldKind, raw: string): NfoValue | undefined {
  const text = raw.trim();
  switch (kind) {
    case "text":
      return text === "" ? undefined : text;
    case "int":
      return /^-?\d+$/.test(text) ? Number(text) : undefined;
    case "number": {
      const n = Number(text);
      return text !== "" && Number.isFinite(n) ? n : undefined;
    }
    case "list": {
      const items = text
        .split(/[\n,，]/)
        .map((s) => s.trim())
        .filter((s) => s !== "");
      return items.length > 0 ? items : undefined;
    }
    default: {
      const unreachable: never = kind;
      return unreachable;
    }
  }
}

function valueToDraft(value: NfoValue): string {
  if (value == null) return "";
  return Array.isArray(value) ? value.join("\n") : String(value);
}

function ValueView({ value }: { value: NfoValue }) {
  const { t } = useTranslation("nfoReviews");
  if (value == null || value === "" || (Array.isArray(value) && value.length === 0)) {
    return (
      <Text size="sm" c="dimmed">
        {t("empty_value")}
      </Text>
    );
  }
  if (Array.isArray(value)) {
    return (
      <Group gap={4}>
        {value.map((v, i) => (
          <Badge key={`${i}:${v}`} variant="light" size="sm">
            {v}
          </Badge>
        ))}
      </Group>
    );
  }
  return (
    <Text size="sm" style={{ wordBreak: "break-word" }}>
      {String(value)}
    </Text>
  );
}

function CustomDialog({
  item,
  saving,
  onClose,
  onSubmit,
}: {
  item: NfoReviewItem;
  saving: boolean;
  onClose: () => void;
  onSubmit: (value: NonNullable<NfoValue>) => void;
}) {
  const { t } = useTranslation("nfoReviews");
  const kind = FIELD_KIND[item.field];
  const [draft, setDraft] = useState(() => valueToDraft(item.online_value ?? item.nfo_value));
  const [invalid, setInvalid] = useState(false);

  const hint =
    kind === "list" ? t("custom.listHint") : kind === "int" ? t("custom.intHint") : undefined;

  function submit() {
    const value = parseCustomValue(kind, draft);
    if (value == null) {
      setInvalid(true);
      return;
    }
    onSubmit(value);
  }

  return (
    <FormModal
      opened
      onClose={onClose}
      title={`${t("custom.title")}: ${t(FIELD_I18N_KEY[item.field])}`}
      size="simple"
      stickyFooter={false}
      submitting={saving}
      submitLabel={t("custom.confirm")}
      onSubmit={submit}
    >
      <Stack gap="sm">
        <Textarea
          autosize
          minRows={kind === "list" || item.field === "plot" ? 4 : 1}
          maxRows={12}
          description={kind === "number" ? t("custom.numberHint") : hint}
          value={draft}
          error={invalid ? t("custom.invalid") : undefined}
          onChange={(e) => {
            setDraft(e.currentTarget.value);
            setInvalid(false);
          }}
          data-autofocus
        />
      </Stack>
    </FormModal>
  );
}

/** 从「落盘前确认」跳来时 (``focus``): 等目标行渲染出来后滚到它并短暂描边; 它不在当前页 / 已处理时什么也不做. */
function useFocusRow(tab: string, focus: number | undefined) {
  useEffect(() => {
    if (focus == null) return;
    let tries = 0;
    const timer = window.setInterval(() => {
      const row = document.getElementById(`review-${tab}-${focus}`);
      tries += 1;
      if (row != null) {
        window.clearInterval(timer);
        row.scrollIntoView({ block: "center", behavior: "smooth" });
        row.style.outline = "2px solid var(--mantine-color-yellow-5)";
        window.setTimeout(() => {
          row.style.outline = "";
        }, 3000);
      } else if (tries >= 15) {
        window.clearInterval(timer);
      }
    }, 200);
    return () => window.clearInterval(timer);
  }, [tab, focus]);
}

function NfoReviewsPage() {
  const { t } = useTranslation("nfoReviews");
  const narrow = useNarrowViewport("md");
  const { tab, focus, film } = Route.useSearch();
  const navigate = Route.useNavigate();
  const queryClient = useQueryClient();
  useFocusRow(tab, focus);
  const filmNumber = useQuery({
    ...getMetadataOptions({ path: { metadata_id: film ?? 0 } }),
    enabled: film != null,
  }).data?.metadata.number;
  // 别的标签页里处理完一条, 「落盘前确认」的汇总、列表与徽标要跟着刷新.
  // 连续处理几条只重算一次 (停手 1.5 秒后).
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const unsubscribe = queryClient.getMutationCache().subscribe((event) => {
      if (event.type === "updated" && event.action.type === "success") {
        clearTimeout(timer);
        timer = setTimeout(() => {
          void queryClient.invalidateQueries({ queryKey: countUnresolvedQueryKey() });
          void queryClient.invalidateQueries({ queryKey: listUnresolvedQueryKey() });
        }, 1500);
      }
    });
    return () => {
      clearTimeout(timer);
      unsubscribe();
    };
  }, [queryClient]);
  const identityPending = useIdentityPendingCount();
  const duplicatePending = useDuplicatePendingCount();
  const seriesPending = useSeriesFolderPendingCount();
  const nfoPending = useNfoPendingCount();
  const dedupPending = useFacetDedupPendingCount();
  const costarPending = useCostarPendingCount();
  const unmaskPending = useUnmaskPendingCount();
  const imagePending = useImageReviewPendingCount();
  const unresolvedBlocked = useUnresolvedBlockedCount();
  const placeholderPending = useQuery(getPlaceholderReviewOptions()).data?.suspects.length ?? 0;
  /** 分页上的待办数; 没列的分页自己在内容里报数. */
  const counts: Partial<Record<ReviewTab, number>> = {
    identity: identityPending,
    duplicates: duplicatePending,
    series: seriesPending,
    nfo: nfoPending,
    facetDedup: dedupPending,
    costars: costarPending,
    unmask: unmaskPending,
    images: imagePending,
    unresolved: unresolvedBlocked,
    placeholders: placeholderPending,
  };
  const groups = TAB_GROUPS.map((group) => (
    <div key={group.key} role="presentation" className={classes.group}>
      <Text size="xs" c="dimmed" px="xs" className={classes.groupLabel}>
        {t(`tabGroups.${group.key}`)}
      </Text>
      <div role="presentation" className={classes.groupTabs}>
        {group.tabs.map((item) => {
          const count = counts[item] ?? 0;
          return (
            <Tabs.Tab
              key={item}
              value={item}
              px="xs"
              rightSection={
                count > 0 ? (
                  <CountBadge
                    count={count}
                    variant={item === tab && !narrow ? "white" : undefined}
                    color={BLOCKING_TABS.has(item) ? toneColor("warning") : undefined}
                  />
                ) : undefined
              }
            >
              {t(`tabs.${item}`)}
            </Tabs.Tab>
          );
        })}
      </div>
    </div>
  ));
  return (
    <Stack gap="md">
      <PageHeader title={t("title")} description={t("description")} />
      {/* (fork) 宽屏时分页按组竖排在左侧, 11 个一眼看全; 放不下时收成一行横向滚动. */}
      <Tabs
        orientation={narrow ? "horizontal" : "vertical"}
        variant={narrow ? "default" : "pills"}
        value={tab}
        onChange={(v) => {
          const next = TABS.find((x) => x === v);
          // 各页签的排序各记各的, 换过去时带上那边上次的.
          if (next != null) {
            void navigate({ search: { ...tabView("/nfo-reviews", next), tab: next } });
          }
        }}
        keepMounted={false}
      >
        {narrow ? (
          <ScrollTabsList className={classes.groups}>{groups}</ScrollTabsList>
        ) : (
          <Tabs.List className={classes.side}>{groups}</Tabs.List>
        )}
        <Box className={classes.content}>
          {film != null && FILM_TABS.has(tab) && (
            <Group gap="xs" pt={narrow ? "md" : undefined} pb={narrow ? undefined : "md"}>
              <Badge size="sm" variant="light" color={toneColor("progress")}>
                {t("filmFilter", { number: filmNumber ?? `#${film}` })}
              </Badge>
              <Button
                size="compact-xs"
                variant="subtle"
                onClick={() => void navigate({ search: { ...tabView("/nfo-reviews", tab), tab } })}
              >
                {t("filmFilterClear")}
              </Button>
            </Group>
          )}
          <Tabs.Panel value="nfo" pt={narrow ? "md" : undefined}>
            <NfoConflicts film={film} />
          </Tabs.Panel>
          <Tabs.Panel value="series" pt={narrow ? "md" : undefined}>
            <SeriesFolderReviews />
          </Tabs.Panel>
          <Tabs.Panel value="duplicates" pt={narrow ? "md" : undefined}>
            <DuplicateReviews />
          </Tabs.Panel>
          <Tabs.Panel value="identity" pt={narrow ? "md" : undefined}>
            <IdentityReviews />
          </Tabs.Panel>
          <Tabs.Panel value="facetDedup" pt={narrow ? "md" : undefined}>
            <FacetDedupReviews />
          </Tabs.Panel>
          <Tabs.Panel value="costars" pt={narrow ? "md" : undefined}>
            <CostarReviews film={film} />
          </Tabs.Panel>
          <Tabs.Panel value="unmask" pt={narrow ? "md" : undefined}>
            <UnmaskReviews metadataId={film} />
          </Tabs.Panel>
          <Tabs.Panel value="unresolved" pt={narrow ? "md" : undefined}>
            <UnresolvedReviews />
          </Tabs.Panel>
          <Tabs.Panel value="images" pt={narrow ? "md" : undefined}>
            <ImageReviews film={film} />
          </Tabs.Panel>
          {/* (fork) 成果清单核对、占位图审核. */}
          <Tabs.Panel value="outputs" pt={narrow ? "md" : undefined}>
            <OutputsCard />
          </Tabs.Panel>
          <Tabs.Panel value="placeholders" pt={narrow ? "md" : undefined}>
            <PlaceholderReviewCard />
          </Tabs.Panel>
        </Box>
      </Tabs>
    </Stack>
  );
}

function NfoConflicts({ film }: { film?: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [status, setStatus] = useUrlEnum("status", STATUSES, "pending");
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);
  const [customTarget, setCustomTarget] = useState<NfoReviewItem | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const retry = useReviewRetry();

  const { data, isPending, error, refetch } = useQuery(
    listNfoReviewsOptions({
      query: {
        status,
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
        sort: sortBy,
        order,
        ...(film != null ? { metadata_id: film } : {}),
      },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));
  const canRetry = status === "pending";
  const allOnPage = items.length > 0 && items.every((i) => selected.has(i.id));

  /** 换排序即清空多选: 原先勾的行可能已经不在眼前. */
  function sortBySelecting(field: Parameters<typeof onSort>[0]) {
    setSelected(new Set());
    onSort(field);
  }

  function toggle(id: number, on: boolean) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  /** 表头复选框只作用于本页, 不动其它页已选的条目. */
  function togglePage(on: boolean) {
    setSelected((prev) => {
      const next = new Set(prev);
      for (const i of items) {
        if (on) next.add(i.id);
        else next.delete(i.id);
      }
      return next;
    });
  }

  const resolve = useMutation({
    ...resolveNfoReviewMutation(),
    onSuccess: (res) => {
      void queryClient.invalidateQueries({ queryKey: listNfoReviewsQueryKey() });
      setCustomTarget(null);
      notifications.show({ message: t("resolved"), color: notificationColor("success") });
      if (res.organize_task_ids.length > 0) {
        notifications.show({
          message: t("organizeQueued", { num: res.organize_task_ids.length }),
          color: notificationColor("submitted"),
        });
      }
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });

  function choose(item: NfoReviewItem, choice: NfoReviewChoice, value?: NonNullable<NfoValue>) {
    // (fork) 写值会锁定字段, 库开了自动整理时还会排整理: 先问.
    void confirm({
      title: t("resolveConfirm.title", { number: item.number }),
      message: t("resolveConfirm.message"),
      confirmLabel: t("common:actions.confirm"),
      danger: false,
    }).then((ok) => {
      if (!ok) return;
      resolve.mutate({
        path: { review_id: item.id },
        body: value === undefined ? { choice } : { choice, value },
      });
    });
  }

  return (
    <>
      <ReviewTabLayout
        toggle={
          <EnumToggle
            options={STATUSES}
            value={status}
            getLabel={(s) => t(STATUS_I18N_KEY[s])}
            onChange={(next) => {
              setStatus(next);
              setSelected(new Set());
            }}
          />
        }
        count={data?.total}
        toolbar={
          canRetry && (
            <>
              <RetryAllButton
                retry={retry}
                kind="field"
                onAccepted={() => setSelected(new Set())}
              />
              <RejudgeButton
                kind="nfo_field"
                metadataIds={film != null ? [film] : undefined}
                scope={film != null ? "film" : "all"}
              />
            </>
          )
        }
        belowToolbar={
          canRetry && (
            <RetryToolbar
              retry={retry}
              kind="field"
              selected={[...selected]}
              onAccepted={() => setSelected(new Set())}
            />
          )
        }
        loading={isPending}
        error={error}
        onRetry={() => void refetch()}
        empty={items.length === 0}
        emptyMessage={t(EMPTY_I18N_KEY[status])}
        page={page}
        totalPages={totalPages}
        onPageChange={setPage}
      >
        <Table.ScrollContainer minWidth={1000} type="native">
          <Table verticalSpacing="sm" highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                {canRetry && (
                  <Table.Th w={36}>
                    <Checkbox
                      size="xs"
                      aria-label={t("retry.selectAll")}
                      checked={allOnPage}
                      indeterminate={!allOnPage && items.some((i) => selected.has(i.id))}
                      onChange={(e) => togglePage(e.currentTarget.checked)}
                    />
                  </Table.Th>
                )}
                <SortableTh
                  field="number"
                  label={t("columns.number")}
                  sortBy={sortBy}
                  order={order}
                  onSort={sortBySelecting}
                  w={150}
                />
                <SortableTh
                  field="field"
                  label={t("columns.field")}
                  sortBy={sortBy}
                  order={order}
                  onSort={sortBySelecting}
                  w={100}
                />
                <Table.Th>{t("columns.nfo")}</Table.Th>
                <Table.Th>{t("columns.online")}</Table.Th>
                <SortableTh
                  field="verdict"
                  label={t("columns.verdict")}
                  sortBy={sortBy}
                  order={order}
                  onSort={sortBySelecting}
                  w={180}
                />
                <Table.Th w={320}>{t("columns.actions")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.id} id={`review-nfo-${item.id}`}>
                  {canRetry && (
                    <Table.Td>
                      <Checkbox
                        size="xs"
                        aria-label={t("retry.select")}
                        checked={selected.has(item.id)}
                        onChange={(e) => toggle(item.id, e.currentTarget.checked)}
                      />
                    </Table.Td>
                  )}
                  <Table.Td>
                    <OriginLink
                      kind="meta"
                      id={item.metadata_id}
                      style={{
                        color: "var(--mantine-color-anchor)",
                        fontWeight: 600,
                        fontSize: "var(--mantine-font-size-sm)",
                      }}
                    >
                      {item.number}
                    </OriginLink>
                    {item.title != null && (
                      <Text size="xs" c="dimmed" lineClamp={2}>
                        {item.title}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Text size="sm">{t(FIELD_I18N_KEY[item.field])}</Text>
                  </Table.Td>
                  <Table.Td>
                    <ValueView value={item.nfo_value} />
                  </Table.Td>
                  <Table.Td>
                    <ValueView value={item.online_value} />
                  </Table.Td>
                  <Table.Td>
                    <Stack gap={2}>
                      {item.choice != null && (
                        <Badge size="sm" variant="light">
                          {t(CHOICE_I18N_KEY[item.choice])}
                        </Badge>
                      )}
                      {item.confidence != null && (
                        <Text size="xs" c="dimmed">
                          {t("confidence", { value: item.confidence.toFixed(2) })}
                        </Text>
                      )}
                      {item.reason !== "" && (
                        <Text size="xs" c="dimmed" style={{ wordBreak: "break-word" }}>
                          {item.reason}
                        </Text>
                      )}
                      {item.status === "llm" && <RejudgeNote kind="nfo_field" rowId={item.id} />}
                    </Stack>
                  </Table.Td>
                  <Table.Td>
                    <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending || retry.isBusyField(item.id)}
                        onClick={() => choose(item, "nfo")}
                      >
                        {t("actions.useNfo")}
                      </Button>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={resolve.isPending || retry.isBusyField(item.id)}
                        onClick={() => choose(item, "online")}
                      >
                        {t("actions.useOnline")}
                      </Button>
                      {UNION_FIELDS.has(item.field) && (
                        <Button
                          size="compact-xs"
                          variant="light"
                          disabled={resolve.isPending || retry.isBusyField(item.id)}
                          onClick={() => choose(item, "union")}
                        >
                          {t("actions.union")}
                        </Button>
                      )}
                      <Button
                        size="compact-xs"
                        variant="default"
                        disabled={resolve.isPending || retry.isBusyField(item.id)}
                        onClick={() => setCustomTarget(item)}
                      >
                        {t("actions.custom")}
                      </Button>
                      {item.status === "pending" && (
                        <Button
                          size="compact-xs"
                          variant="subtle"
                          loading={retry.isBusyField(item.id)}
                          disabled={retry.submitting}
                          onClick={() => retry.retry({ field_review_ids: [item.id] })}
                        >
                          {retry.isBusyField(item.id) ? t("retry.retrying") : t("retry.button")}
                        </Button>
                      )}
                    </Group>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </ReviewTabLayout>
      {customTarget != null && (
        <CustomDialog
          item={customTarget}
          saving={resolve.isPending}
          onClose={() => setCustomTarget(null)}
          onSubmit={(value) => choose(customTarget, "custom", value)}
        />
      )}
    </>
  );
}
