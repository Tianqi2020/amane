import {
  Badge,
  Box,
  Button,
  Checkbox,
  Group,
  Radio,
  Stack,
  Table,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useUrlEnum, useUrlPage, useUrlSort } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  getBatchSuggestionsOptions,
  getBatchSuggestionsQueryKey,
  getConfigOptions,
  getFacetDedupReviewSourcesOptions,
  listFacetDedupReviewsOptions,
  listFacetDedupReviewsQueryKey,
  mergeFacetDedupReviewMutation,
  rejectFacetDedupReviewMutation,
  undoFacetDedupReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import { batchConfirm } from "@/client/sdk.gen";
import type {
  FacetDedupReviewItem,
  FacetDedupSortField,
  FacetNameBrief,
  FacetDedupSource,
  FacetDedupStatus,
  FacetKind,
} from "@/client/types.gen";
import {
  BriefFilms,
  FacetNameSources,
  SourceCounts,
} from "@/components/reviews/facet-name-sources";
import { EnumToggle } from "@/components/common/enum-toggle";
import { SortableTh } from "@/components/common/sortable-th";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { extractErrorMessage } from "@/lib/api-error";
import { useUndoToast, withUndoBatch } from "@/lib/undo-toast";
import { confirm, confirmWithCheckbox } from "@/lib/confirm";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { toneColor } from "@/lib/ui-colors";

const PAGE_SIZE = 50;
type View = "pending" | "history";
const VIEWS = ["pending", "history"] as const satisfies readonly View[];
const VIEW_STATUSES: Record<View, FacetDedupStatus[]> = {
  pending: ["pending"],
  history: ["merged", "auto_merged", "withdrawn", "rejected"],
};
/** 自填新名的单选值; 组内写法不会与它重名 (写法里不会出现这个控制字符). */
/** 「显示全部」向接口要的影片数上限 (接口最多 500). */
const SOURCES_ALL_LIMIT = 500;
const CUSTOM = "\u0000custom";

const KIND_I18N_KEY = exhaustiveRecord<FacetKind>()({
  actor: "facetDedup.kinds.actor",
  director: "facetDedup.kinds.director",
  tag: "facetDedup.kinds.tag",
  studio: "facetDedup.kinds.studio",
  publisher: "facetDedup.kinds.publisher",
  series: "facetDedup.kinds.series",
  user_tag: "facetDedup.kinds.user_tag",
} as const satisfies Record<FacetKind, ParseKeys<"nfoReviews">>);

const SOURCE_I18N_KEY = exhaustiveRecord<FacetDedupSource>()({
  key: "facetDedup.source.key",
  rule: "facetDedup.source.rule",
  llm: "facetDedup.source.llm",
  sougouwiki: "facetDedup.source.sougouwiki",
  manual: "facetDedup.source.manual",
  unmask: "facetDedup.source.unmask",
  site_id: "facetDedup.source.site_id",
  cast_name: "facetDedup.source.cast_name",
  llm_undecided: "facetDedup.source.llm_undecided",
  auto_distinct: "facetDedup.source.auto_distinct",
} as const satisfies Record<FacetDedupSource, ParseKeys<"nfoReviews">>);

const STATUS_I18N_KEY = exhaustiveRecord<FacetDedupStatus>()({
  pending: "facetDedup.status.pending",
  merged: "facetDedup.status.merged",
  rejected: "facetDedup.status.rejected",
  auto_merged: "facetDedup.status.auto_merged",
  undone: "facetDedup.status.undone",
  renamed: "facetDedup.status.renamed",
  withdrawn: "facetDedup.status.withdrawn",
} as const satisfies Record<FacetDedupStatus, ParseKeys<"nfoReviews">>);

/** 默认标准名: 大模型或规则给的建议, 没有就取影片数最多的写法. */
function defaultCanonical(item: FacetDedupReviewItem): string {
  if (item.suggested_canonical != null && item.names.includes(item.suggested_canonical)) {
    return item.suggested_canonical;
  }
  return item.names.reduce((best, name) =>
    (item.counts[name] ?? 0) > (item.counts[best] ?? 0) ? name : best,
  );
}

/** 待审标签上的待审数量. */
export function useFacetDedupPendingCount(): number {
  const { data } = useQuery(
    listFacetDedupReviewsOptions({ query: { status: ["pending"], offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

const SORT_FIELDS = ["kind", "names", "verdict"] as const satisfies readonly FacetDedupSortField[];

/** 合并 / 撤销这一类会不会改写 NFO: 关了「同步 NFO」后不改; 导演等分类不在同步范围内 (后端 NFO_SYNC_KINDS). */
function useSyncsNfo(): (kind: FacetKind) => boolean {
  const { data: config } = useQuery(getConfigOptions());
  const enabled = config?.facet_dedup?.sync_nfo !== false;
  return (kind) => enabled && kind !== "director" && kind !== "user_tag";
}

/** 建议批量确认: 大模型给过建议名、把握度达到门槛的待审组, 一键按建议名合并整批 (每组仍可单独撤销). */
export function BatchConfirmButton() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const showUndo = useUndoToast();
  const syncsNfo = useSyncsNfo();
  const { data } = useQuery(getBatchSuggestionsOptions());
  const run = useMutation({
    mutationFn: (options: Parameters<typeof batchConfirm>[0]) =>
      withUndoBatch(batchConfirm({ ...options, throwOnError: true })),
    onSuccess: (res) => {
      const failed = Object.keys(res.failed).length;
      const skipped = res.skipped?.length ?? 0;
      showUndo(
        [
          t("facetDedup.batch.done", { merged: res.merged.length, failed }),
          skipped > 0 ? t("facetDedup.batch.skipped", { skipped }) : null,
        ]
          .filter(Boolean)
          .join(" "),
        failed > 0 || skipped > 0 ? "yellow" : "teal",
        res.undoBatch,
      );
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: listFacetDedupReviewsQueryKey() });
      void queryClient.invalidateQueries({ queryKey: getBatchSuggestionsQueryKey() });
    },
  });
  const total = data?.total ?? 0;
  if (total === 0) return null;
  async function onClick() {
    // 点按钮时列出的这几组; 之后新进的、超出清单上限的都不带上.
    const listed = (data?.items ?? []).flatMap((item) =>
      item.suggested_canonical == null
        ? []
        : [{ id: item.id, names: item.names, suggested_canonical: item.suggested_canonical }],
    );
    const rest = total - listed.length;
    const syncs = (data?.items ?? []).some(
      (item) => item.suggested_canonical != null && syncsNfo(item.kind),
    );
    const ok = await confirm({
      title: t("facetDedup.batch.confirmTitle"),
      message: [
        t("facetDedup.batch.confirmMessage", {
          total: listed.length,
          threshold: Math.round((data?.threshold ?? 0.9) * 100),
        }),
        syncs ? t("facetDedup.syncNote") : null,
        rest > 0 ? t("facetDedup.batch.confirmRest", { rest }) : null,
      ]
        .filter(Boolean)
        .join(" "),
      confirmLabel: t("facetDedup.batch.confirm"),
      danger: false,
    });
    if (ok) run.mutate({ body: { items: listed } });
  }
  return (
    <Button size="sm" variant="light" loading={run.isPending} onClick={() => void onClick()}>
      {t("facetDedup.batch.button", { total })}
    </Button>
  );
}

/** 分类重名审核: 查重任务拿不准的几组写法, 以及已合并组的历史 (可撤销). */
export function FacetDedupReviews() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const syncsNfo = useSyncsNfo();
  const [view, setView] = useUrlEnum("view", VIEWS, "pending");
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);

  const { data, isPending, error, refetch } = useQuery(
    listFacetDedupReviewsOptions({
      // 一个请求带齐整页每个写法的语言判断和各站计数, 不逐行再请求.
      query: {
        status: VIEW_STATUSES[view],
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
        with_sources: true,
        sort: sortBy,
        order,
      },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));

  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  // 成败都重取: 409 说明别处已处理过这一组.
  const onSettled = () =>
    queryClient.invalidateQueries({ queryKey: listFacetDedupReviewsQueryKey() });

  const merge = useMutation({
    ...mergeFacetDedupReviewMutation(),
    onSuccess: () => notifications.show({ message: t("facetDedup.merged"), color: "teal" }),
    onError,
    onSettled,
  });
  const reject = useMutation({
    ...rejectFacetDedupReviewMutation(),
    onSuccess: () => notifications.show({ message: t("facetDedup.rejected"), color: "teal" }),
    onError,
    onSettled,
  });
  const undo = useMutation({
    ...undoFacetDedupReviewMutation(),
    onSuccess: (res) => {
      // 演员撤销: 合并后被改过没还原的字段 / 整组, 以及没能建回的同名实体, 逐条告诉用户.
      const actorNotes: string[] = [];
      if (res.skipped_fields?.length) {
        actorNotes.push(
          t("facetDedup.undoneFieldsSkipped", { fields: res.skipped_fields.join(", ") }),
        );
      }
      if (res.skipped_groups?.length) {
        actorNotes.push(t("facetDedup.undoneGroupSkipped"));
      }
      if (res.name_conflicts?.length) {
        actorNotes.push(
          t("facetDedup.undoneNameConflict", {
            names: res.name_conflicts.join(t("common:settingsForm.nameSeparator")),
          }),
        );
      }
      for (const message of actorNotes) {
        notifications.show({ message, color: "yellow", autoClose: false });
      }
      const skipped = res.skipped ?? 0;
      if (skipped === 0) {
        if (actorNotes.length === 0)
          notifications.show({ message: t("facetDedup.undone"), color: "teal" });
        return;
      }
      // 之后又被改过的影片不动; 一部都没改回时用警告色并说明原因.
      notifications.show({
        message: t(res.restored === 0 ? "facetDedup.undoneNothing" : "facetDedup.undoneSkipped", {
          num: skipped,
        }),
        color: "yellow",
      });
    },
    // 409 带后端原因 (如合并后规则又被改过), onError 直接显示.
    onError,
    onSettled,
  });
  const busy = merge.isPending || reject.isPending || undo.isPending;

  async function doMerge(item: FacetDedupReviewItem, canonical: string, names: string[]) {
    // 只靠单个站的别名得出的建议: 先单独确认一次, 再走常规确认.
    if (item.unverified_site != null) {
      const sure = await confirm({
        title: t("facetDedup.unverified.badge", { site: item.unverified_site }),
        message: t("facetDedup.unverified.confirm", { site: item.unverified_site }),
        confirmLabel: t("facetDedup.actions.merge"),
        danger: true,
      });
      if (!sure) return;
    }
    // 标签没有整理模板占位符, 合并只涉及 NFO 里的名字.
    const syncNfoHere = syncsNfo(item.kind);
    const offersReorganize = item.kind !== "tag";
    const options = {
      title: t("facetDedup.confirmMergeTitle"),
      message: (
        <Stack gap="xs">
          <Text size="sm">
            {t("facetDedup.confirmMerge", { num: names.length, name: canonical })}
          </Text>
          {syncNfoHere && (
            <>
              <Text size="xs" c="dimmed">
                {t("facetDedup.syncNote")}
              </Text>
              {offersReorganize && (
                <Text size="xs" c="dimmed">
                  {t("facetDedup.reorganizeWarning")}
                </Text>
              )}
            </>
          )}
        </Stack>
      ),
      confirmLabel: t("facetDedup.actions.merge"),
      danger: false,
      confirmColor: toneColor("warning"),
    };
    // 整理是同步 NFO 之后的步骤, 关了同步就没有勾选项.
    const { ok, checked } =
      syncNfoHere && offersReorganize
        ? await confirmWithCheckbox({
            ...options,
            checkbox: { label: t("facetDedup.reorganizeLabel") },
          })
        : { ok: await confirm(options), checked: false };

    if (!ok) return;
    merge.mutate({
      path: { review_id: item.id },
      body: {
        canonical,
        reorganize: checked,
        // 前面已经单独确认过「未核实」, 后端对这类建议要求带上它.
        confirm_unverified: item.unverified_site != null,
        names,
      },
    });
  }

  async function doUndo(item: FacetDedupReviewItem) {
    const syncNfoHere = syncsNfo(item.kind);
    const ok = await confirm({
      title: t("facetDedup.actions.undo"),
      message: t(syncNfoHere ? "facetDedup.confirmUndo" : "facetDedup.confirmUndoNoSync", {
        name: item.decided_canonical ?? "",
      }),
      confirmLabel: t("facetDedup.actions.undo"),
      danger: false,
      confirmColor: toneColor("warning"),
    });
    if (ok) undo.mutate({ path: { review_id: item.id } });
  }

  return (
    <ReviewTabLayout
      toggle={
        <EnumToggle
          options={VIEWS}
          value={view}
          getLabel={(v) => t(`facetDedup.view.${v}`)}
          onChange={(next) => {
            setView(next);
          }}
        />
      }
      toolbar={
        view === "pending" ? (
          <Group gap="xs">
            <BatchConfirmButton />
            <RejudgeButton kind="facet_dedup" />
          </Group>
        ) : undefined
      }
      loading={isPending}
      error={error}
      onRetry={() => void refetch()}
      empty={items.length === 0}
      emptyMessage={t(view === "pending" ? "facetDedup.emptyPending" : "facetDedup.emptyHistory")}
      page={page}
      totalPages={totalPages}
      onPageChange={setPage}
    >
      <Table.ScrollContainer minWidth={900} type="native">
        <Table verticalSpacing="sm" highlightOnHover>
          <Table.Thead>
            <Table.Tr>
              <SortableTh
                field="kind"
                label={t("facetDedup.columns.kind")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
                w={90}
              />
              <SortableTh
                field="names"
                label={t(
                  view === "pending" ? "facetDedup.columns.names" : "facetDedup.columns.result",
                )}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
              />
              <SortableTh
                field="verdict"
                label={t("facetDedup.columns.verdict")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
                w={240}
              />
              <Table.Th w={220}>{t("columns.actions")}</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((item) =>
              item.status === "pending" ? (
                <PendingRow
                  key={item.id}
                  item={item}
                  busy={busy}
                  onMerge={(canonical, names) => void doMerge(item, canonical, names)}
                  onReject={() =>
                    reject.mutate({ path: { review_id: item.id }, body: { names: item.names } })
                  }
                />
              ) : (
                <HistoryRow
                  key={item.id}
                  item={item}
                  busy={busy}
                  onUndo={() => void doUndo(item)}
                />
              ),
            )}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </ReviewTabLayout>
  );
}

function Verdict({ item }: { item: FacetDedupReviewItem }) {
  const { t } = useTranslation("nfoReviews");
  return (
    <Stack gap={2}>
      {item.unverified_site != null && (
        <Tooltip label={t("facetDedup.unverified.hint", { site: item.unverified_site })}>
          <Badge
            size="sm"
            color="red"
            variant="filled"
            w="fit-content"
            style={{ height: "auto", whiteSpace: "normal", padding: "2px 8px" }}
          >
            {t("facetDedup.unverified.badge", { site: item.unverified_site })}
          </Badge>
        </Tooltip>
      )}
      {item.batch_hold != null && (
        <Tooltip label={t("facetDedup.batchHold.hint")}>
          <Badge
            size="sm"
            color="yellow"
            variant="light"
            w="fit-content"
            style={{ height: "auto", whiteSpace: "normal", padding: "2px 8px" }}
          >
            {t(`facetDedup.batchHold.${item.batch_hold}`)}
          </Badge>
        </Tooltip>
      )}
      <Badge size="sm" variant="light" w="fit-content">
        {t(SOURCE_I18N_KEY[item.source])}
      </Badge>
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
    </Stack>
  );
}

/** 写法的文字 / 语言标记, 如 [日]、[简]; 悬停显示判断依据. */
function ScriptBadge({ info }: { info: FacetNameBrief | undefined }) {
  const { t } = useTranslation("nfoReviews");
  if (info == null) return null;
  return (
    <Tooltip label={info.script_basis} multiline maw={320}>
      <Text
        span
        size="xs"
        c={
          info.script === "han" || info.script === "mixed"
            ? toneColor("warning")
            : toneColor("progress")
        }
        style={{ cursor: "help" }}
      >
        [{t(`facetDedup.script.${info.script}`)}]
      </Text>
    </Tooltip>
  );
}

function PendingRow({
  item,
  busy,
  onMerge,
  onReject,
}: {
  item: FacetDedupReviewItem;
  busy: boolean;
  onMerge: (canonical: string, names: string[]) => void;
  onReject: () => void;
}) {
  const { t } = useTranslation("nfoReviews");
  const [picked, setPicked] = useState(() => defaultCanonical(item));
  const [custom, setCustom] = useState("");
  // 来源要全量读各站快照, 点开才请求.
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const {
    data: sources,
    isLoading: sourcesLoading,
    error: sourcesError,
  } = useQuery({
    ...getFacetDedupReviewSourcesOptions({
      path: { review_id: item.id },
      query: showAll ? { limit: SOURCES_ALL_LIMIT } : undefined,
    }),
    enabled: sourcesOpen,
  });
  const [included, setIncluded] = useState<ReadonlySet<string>>(() => new Set(item.names));

  const names = item.names.filter((n) => included.has(n));
  // 标准名被取消勾选时退回第一个仍勾选的写法.
  const effective = picked === CUSTOM || included.has(picked) ? picked : (names[0] ?? CUSTOM);
  const canonical = effective === CUSTOM ? custom.trim() : effective;
  const canMerge = names.length >= 2 && canonical !== "";

  function toggle(name: string, on: boolean) {
    const next = new Set(included);
    if (on) next.add(name);
    else next.delete(name);
    setIncluded(next);
  }

  return (
    <Table.Tr id={`review-facetDedup-${item.id}`}>
      <Table.Td>
        <Text size="sm">{t(KIND_I18N_KEY[item.kind])}</Text>
      </Table.Td>
      <Table.Td>
        <Radio.Group value={effective} onChange={setPicked}>
          <Stack gap={6}>
            {item.names.map((name) => {
              const brief = item.name_info?.[name];
              return (
                <Stack key={name} gap={2}>
                  <Group gap="xs" wrap="nowrap">
                    <Checkbox
                      size="xs"
                      aria-label={t("facetDedup.includeName", { name })}
                      checked={included.has(name)}
                      onChange={(e) => toggle(name, e.currentTarget.checked)}
                    />
                    <Radio
                      size="xs"
                      value={name}
                      disabled={!included.has(name)}
                      label={
                        <Text size="sm" span style={{ wordBreak: "break-word" }}>
                          <ScriptBadge info={brief} /> {name}{" "}
                          <Text span size="xs" c="dimmed">
                            {t("facetDedup.count", { num: item.counts[name] ?? 0 })}
                          </Text>
                        </Text>
                      }
                    />
                  </Group>
                  <Box ml={44}>
                    {brief != null && (
                      <SourceCounts
                        sources={brief.sources}
                        inferredSources={brief.inferred_sources}
                      />
                    )}
                    {!sourcesOpen && <BriefFilms brief={brief} />}
                    {sourcesOpen && <FacetNameSources info={sources?.names[name]} />}
                  </Box>
                </Stack>
              );
            })}
            <Group gap="xs" wrap="nowrap">
              <Radio size="xs" value={CUSTOM} label={t("facetDedup.custom")} />
              <TextInput
                size="xs"
                value={custom}
                placeholder={t("facetDedup.customPlaceholder")}
                onChange={(e) => {
                  setCustom(e.currentTarget.value);
                  setPicked(CUSTOM);
                }}
              />
            </Group>
          </Stack>
        </Radio.Group>
        <Button
          size="compact-xs"
          variant="subtle"
          mt={4}
          loading={sourcesOpen && sourcesLoading}
          aria-expanded={sourcesOpen}
          onClick={() => setSourcesOpen((v) => !v)}
        >
          {t(sourcesOpen ? "facetDedup.sources.hide" : "facetDedup.sources.show")}
        </Button>
        {sourcesOpen &&
          !showAll &&
          Object.values(sources?.names ?? {}).some((n) => n.total > n.films.length) && (
            <Button
              size="compact-xs"
              variant="subtle"
              mt={4}
              ml={4}
              onClick={() => setShowAll(true)}
            >
              {t("facetDedup.sources.showAll")}
            </Button>
          )}
        {sourcesOpen && sourcesError != null && (
          <Text size="xs" c="red">
            {extractErrorMessage(sourcesError, t("facetDedup.sources.loadFailed"))}
          </Text>
        )}
        {names.length < 2 && (
          <Text size="xs" c={toneColor("warning")} mt={4}>
            {t("facetDedup.needTwo")}
          </Text>
        )}
      </Table.Td>
      <Table.Td>
        <Verdict item={item} />
      </Table.Td>
      <Table.Td>
        <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
          <Button
            size="compact-xs"
            variant="light"
            disabled={busy || !canMerge}
            onClick={() => onMerge(canonical, names)}
          >
            {t("facetDedup.actions.merge")}
          </Button>
          <Button size="compact-xs" variant="default" disabled={busy} onClick={onReject}>
            {t("facetDedup.actions.reject")}
          </Button>
        </Group>
      </Table.Td>
    </Table.Tr>
  );
}

function HistoryRow({
  item,
  busy,
  onUndo,
}: {
  item: FacetDedupReviewItem;
  busy: boolean;
  onUndo: () => void;
}) {
  const { t } = useTranslation("nfoReviews");
  const merged = item.merged_names.length > 0 ? item.merged_names : item.names;
  return (
    <Table.Tr>
      <Table.Td>
        <Text size="sm">{t(KIND_I18N_KEY[item.kind])}</Text>
      </Table.Td>
      <Table.Td>
        <Text size="sm" style={{ wordBreak: "break-word" }}>
          {merged.join(" / ")} → {item.decided_canonical ?? ""}
        </Text>
        <Badge
          size="sm"
          variant="light"
          mt={2}
          color={item.status === "withdrawn" ? toneColor("neutral") : undefined}
        >
          {t(STATUS_I18N_KEY[item.status])}
        </Badge>
        {item.status === "withdrawn" && <RejudgeNote kind="facet_dedup" rowId={item.id} />}
      </Table.Td>
      <Table.Td>
        <Verdict item={item} />
      </Table.Td>
      <Table.Td>
        {item.status !== "withdrawn" && item.status !== "rejected" && (
          <Button size="compact-xs" variant="light" disabled={busy} onClick={onUndo}>
            {t("facetDedup.actions.undo")}
          </Button>
        )}
      </Table.Td>
    </Table.Tr>
  );
}
