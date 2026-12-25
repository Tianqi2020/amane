import { Badge, Button, Card, Group, Stack, Switch, Table, Text, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useUrlEnum, useUrlPage, useUrlSort } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  listUnmaskGroupsOptions,
  listUnmaskGroupsQueryKey,
  resolveUnmaskGroupMutation,
  listUnmaskRecordsOptions,
  listUnmaskRecordsQueryKey,
  resolveUnmaskRecordMutation,
  unmaskTagSourcesOptions,
} from "@/client/@tanstack/react-query.gen";
import type {
  TagRestoreItem,
  UnmaskDecisionAction,
  UnmaskGroup,
  UnmaskGroupFilmState,
  UnmaskGroupResolveRequest,
  UnmaskDecisionView,
  UnmaskRecordItem,
  UnmaskSortField,
  UnmaskSpan,
} from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListPagination } from "@/components/common/list-pagination";
import { QueryError } from "@/components/common/query-error";
import { SortableTh } from "@/components/common/sortable-th";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { OriginLink } from "@/components/common/origin-link";

const PAGE_SIZE = 30;
const GROUP_PAGE_SIZE = 20;
const FILTERS = ["pending", "all"] as const;

/** 待审的还原记录条数 (标签页徽标用). */
export function useUnmaskPendingCount(): number {
  const { data } = useQuery(
    listUnmaskRecordsOptions({ query: { pending_only: true, offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

type Decide = (
  record: UnmaskRecordItem,
  start: number,
  masked: string,
  action: UnmaskDecisionAction | null,
  fill?: string,
) => void;

const STATUS_COLOR: Record<string, string> = {
  applied: toneColor("success"),
  review: toneColor("warning"),
  kept: toneColor("neutral"),
  legacy: toneColor("neutral"),
};

/** 原文里把打码处标出来: 已还原的显示填的字, 其余显示打码字. */
function MarkedText({ record }: { record: UnmaskRecordItem }) {
  const spans = (record.spans ?? []).toSorted((a, b) => a.start - b.start);
  const parts: React.ReactNode[] = [];
  let at = 0;
  for (const span of spans) {
    if (span.start < at) continue;
    parts.push(record.restored.slice(at, span.start));
    parts.push(
      <Text
        key={span.start}
        span
        fw={700}
        c={STATUS_COLOR[span.status] ?? "dimmed"}
        style={{ textDecoration: span.status === "review" ? "underline wavy" : undefined }}
      >
        {record.restored.slice(span.start, span.end)}
      </Text>,
    );
    at = span.end;
  }
  parts.push(record.restored.slice(at));
  return (
    <Text size="sm" style={{ wordBreak: "break-all" }} lineClamp={record.field === "plot" ? 4 : 2}>
      {parts}
    </Text>
  );
}

function decisionOf(
  decisions: UnmaskDecisionView[] | undefined,
  start: number,
  masked: string,
): UnmaskDecisionView | undefined {
  return (decisions ?? []).find((d) => d.start === start && d.masked === masked);
}

function SpanRow({
  record,
  span,
  decide,
  busy,
}: {
  record: UnmaskRecordItem;
  span: UnmaskSpan;
  decide: Decide;
  busy: boolean;
}) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const [custom, setCustom] = useState("");
  const decided = decisionOf(record.decisions, span.start, span.masked);
  const width = span.masked.length;
  const options = span.options ?? [];
  const sources = Object.entries(span.sources ?? {});
  return (
    <Stack gap={4} py={4} style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}>
      <Group gap={6} wrap="wrap">
        <Badge size="sm" variant="light" color={STATUS_COLOR[span.status] ?? "gray"}>
          {t(`unmask.status.${span.status}`)}
        </Badge>
        {span.method != null && (
          <Badge variant="light" size="sm">
            {t(`unmask.method.${span.method}`)}
            {span.confidence != null && ` ${Math.round(span.confidence * 100)}%`}
          </Badge>
        )}
        {span.grade != null && (
          <Badge variant="light" size="sm" color="gray">
            {t(`unmask.grade.${span.grade}`)}
          </Badge>
        )}
        <Text size="sm" ff="monospace">
          {span.context}
        </Text>
      </Group>
      {(sources.length > 0 || span.word != null || span.seen != null || span.reason) && (
        <Text size="xs" c="dimmed">
          {sources.length > 0 &&
            t("unmask.sources", {
              list: sources
                .map(([source, value]) => t("unmask.sourceItem", { source, value }))
                .join(t("common:settingsForm.nameSeparator")),
            })}
          {span.word != null && ` ${t("unmask.word", { word: span.word })}`}
          {span.seen != null && ` ${t("unmask.seen", { num: span.seen })}`}
          {span.reason ? ` ${span.reason}` : ""}
        </Text>
      )}
      <Group gap={4} wrap="wrap">
        {options.map((option) => (
          <Button
            key={option}
            size="compact-xs"
            variant={span.suggestion === option ? "filled" : "light"}
            disabled={busy || (decided?.action === "fill" && decided.fill === option)}
            onClick={() => decide(record, span.start, span.masked, "fill", option)}
          >
            {t("unmask.actions.fill", { fill: option })}
          </Button>
        ))}
        <TextInput
          size="xs"
          w={110}
          placeholder={t("unmask.actions.customPlaceholder", { num: width })}
          value={custom}
          onChange={(e) => setCustom(e.currentTarget.value)}
        />
        <Button
          size="compact-xs"
          variant="light"
          disabled={busy || [...custom].length !== width}
          onClick={() => decide(record, span.start, span.masked, "fill", custom)}
        >
          {t("unmask.actions.fillCustom")}
        </Button>
        <Button
          size="compact-xs"
          variant="default"
          disabled={busy || decided?.action === "keep_masked"}
          onClick={() => decide(record, span.start, span.masked, "keep_masked")}
        >
          {t("unmask.actions.keep")}
        </Button>
        {decided != null && (
          <Button
            size="compact-xs"
            variant="subtle"
            color="gray"
            disabled={busy}
            onClick={() => decide(record, span.start, span.masked, null)}
          >
            {t("unmask.actions.undo")}
          </Button>
        )}
      </Group>
    </Stack>
  );
}

function TagRow({
  record,
  item,
  decide,
  busy,
}: {
  record: UnmaskRecordItem;
  item: TagRestoreItem;
  decide: Decide;
  busy: boolean;
}) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const decided = decisionOf(record.decisions, -1, item.code);
  const sources = Object.entries(item.sources);
  return (
    <Group
      gap={6}
      py={4}
      wrap="wrap"
      style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}
    >
      <Badge size="sm" variant="light" color={STATUS_COLOR[item.status] ?? "gray"}>
        {t(`unmask.status.${item.status}`)}
      </Badge>
      <Text size="sm" fw={600}>
        {item.tag}
      </Text>
      <Badge variant="light" size="sm" color="gray">
        {t(`unmask.grade.${item.grade}`)}
      </Badge>
      <Text size="xs" c="dimmed">
        {t("unmask.sources", {
          list: sources
            .map(([source, value]) => t("unmask.sourceItem", { source, value }))
            .join(t("common:settingsForm.nameSeparator")),
        })}
      </Text>
      {decided == null ? (
        <Button
          size="compact-xs"
          variant="default"
          disabled={busy}
          onClick={() => decide(record, -1, item.code, "skip_category")}
        >
          {t("unmask.actions.skipCategory")}
        </Button>
      ) : (
        <Button
          size="compact-xs"
          variant="subtle"
          color="gray"
          disabled={busy}
          onClick={() => decide(record, -1, item.code, null)}
        >
          {t("unmask.actions.undo")}
        </Button>
      )}
    </Group>
  );
}

const FILM_STATE_COLOR: Record<UnmaskGroupFilmState, string> = {
  pending: toneColor("warning"),
  llm: toneColor("progress"),
  word_manual: toneColor("success"),
  film_manual: toneColor("neutral"),
};

const GROUP_SCOPES = ["all", "films"] as const;
type GroupScope = (typeof GROUP_SCOPES)[number];

/** 一组打码处: 可整组定 (按整词归的组写全库判定, 以后新进的片也照它), 也可只定勾选的几部 (单部判定优先于全库判定). */
function UnmaskGroupRow({
  group,
  busy,
  spinning,
  onResolve,
}: {
  group: UnmaskGroup;
  busy: boolean;
  /** 这一组正在提交: 只有它的按钮转圈. */
  spinning: boolean;
  onResolve: (body: UnmaskGroupResolveRequest) => void;
}) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const [scope, setScope] = useState<GroupScope>("all");
  const [chosen, setChosen] = useState<number[]>([]);
  const byWord = (group.words ?? []).length > 0;
  const films = group.films;
  const metadataIds = chosen;
  const disabled = scope === "films" && metadataIds.length === 0;
  const submit = (action: UnmaskDecisionAction | null, fill?: string) =>
    onResolve({
      key: group.key,
      action,
      fill: fill ?? null,
      scope,
      metadata_ids: scope === "films" ? metadataIds : [],
    });
  const label = (option: string, index: number) =>
    byWord ? (group.words?.[index] ?? option) : option;
  const decision = group.word_decision;
  return (
    <Stack gap={4} py={4} style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}>
      <Group gap={6} wrap="wrap">
        <Text size="sm" fw={600}>
          {byWord ? (group.words ?? []).join(" / ") : group.masked}
        </Text>
        <Badge size="sm" variant="light" color="gray">
          {t("unmask.groups.count", { count: group.count })}
        </Badge>
        {(group.pending ?? 0) > 0 && (
          <Badge size="sm" variant="light" color={toneColor("warning")}>
            {t("unmask.groups.pending", { count: group.pending ?? 0 })}
          </Badge>
        )}
        {decision && (
          <Badge size="sm" variant="light" color={toneColor("success")}>
            {decision.action === "fill"
              ? t("unmask.groups.decidedWord", { word: decision.word ?? "" })
              : t("unmask.groups.decidedKeep")}
          </Badge>
        )}
        {byWord && (
          <EnumToggle
            options={GROUP_SCOPES}
            value={scope}
            onChange={setScope}
            getLabel={(value) =>
              value === "all" ? t("unmask.groups.scopeAll") : t("unmask.groups.scopeFilms")
            }
          />
        )}
      </Group>
      <Group gap={6} wrap="wrap">
        {group.options.map((option, index) => (
          <Button
            key={option}
            size="compact-xs"
            variant={option === group.suggestion ? "filled" : "default"}
            loading={spinning}
            disabled={disabled || busy}
            onClick={() => submit("fill", option)}
          >
            {t("unmask.groups.fillAll", { fill: label(option, index) })}
          </Button>
        ))}
        <Button
          size="compact-xs"
          variant="subtle"
          color="gray"
          loading={spinning}
          disabled={disabled || busy}
          onClick={() => submit("keep_masked")}
        >
          {t("unmask.groups.keepAll")}
        </Button>
        {((scope === "all" && decision) || scope === "films") && (
          <Button
            size="compact-xs"
            variant="subtle"
            color="gray"
            loading={spinning}
            disabled={disabled || busy}
            onClick={() => submit(null)}
          >
            {scope === "all" ? t("unmask.groups.revokeAll") : t("unmask.groups.revokeFilms")}
          </Button>
        )}
      </Group>
      {scope === "films" ? (
        <EnumToggle
          multiple
          options={films.map((film) => film.metadata_id)}
          value={chosen}
          onChange={setChosen}
          getLabel={(_id, index) => {
            const film = films[index];
            if (film === undefined) return "";
            const state = t(`unmask.groups.state.${film.state ?? "pending"}`);
            return `${film.number} ${film.fill ?? ""}${state}`;
          }}
        />
      ) : (
        <Group gap={6} wrap="wrap">
          {films.slice(0, GROUP_FILM_LINKS).map((film) => (
            <Group key={film.metadata_id} gap={2} wrap="nowrap">
              <OriginLink
                kind="meta"
                id={film.metadata_id}
                style={{
                  color: "var(--mantine-color-anchor)",
                  fontSize: "var(--mantine-font-size-xs)",
                }}
              >
                {film.number}
              </OriginLink>
              {byWord && (
                <Text size="xs" c={FILM_STATE_COLOR[film.state ?? "pending"]}>
                  {film.fill ?? ""}
                  {t(`unmask.groups.state.${film.state ?? "pending"}`)}
                </Text>
              )}
            </Group>
          ))}
          {films.length > GROUP_FILM_LINKS && (
            <Text size="xs" c="dimmed">
              {t("unmask.groups.more", { count: films.length - GROUP_FILM_LINKS })}
            </Text>
          )}
        </Group>
      )}
    </Stack>
  );
}

const GROUP_FILM_LINKS = 12;

/** 打码处归组: 几个整词都能填的按候选整词归 (全库同一打码), 其余待审的按「打码字 + 候选写法」归. */
function UnmaskGroups() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [includeDecided, setIncludeDecided] = useState(false);
  const [page, setPage] = useState(1);
  const { data, error, refetch } = useQuery(
    listUnmaskGroupsOptions({ query: { include_decided: includeDecided } }),
  );
  const resolve = useMutation({
    ...resolveUnmaskGroupMutation(),
    onSuccess: (res) =>
      notifications.show({
        message: t("unmask.groups.done", { spans: res.spans, records: res.records }),
        color: Object.keys(res.failed).length > 0 ? "yellow" : "teal",
      }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: listUnmaskGroupsQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listUnmaskRecordsQueryKey() });
    },
  });
  const groups = data?.items ?? [];
  if (error != null && groups.length === 0) {
    return <QueryError error={error} onRetry={() => void refetch()} />;
  }
  if (groups.length === 0 && !includeDecided) return null;
  const totalPages = Math.ceil(groups.length / GROUP_PAGE_SIZE);
  return (
    <Card withBorder padding="sm">
      <Stack gap={6}>
        <Group justify="space-between" wrap="wrap">
          <Text size="sm" fw={600}>
            {t("unmask.groups.title", { count: groups.length })}
          </Text>
          <Switch
            size="xs"
            checked={includeDecided}
            onChange={(event) => {
              setIncludeDecided(event.currentTarget.checked);
              setPage(1);
            }}
            label={t("unmask.groups.includeDecided")}
          />
        </Group>
        <Text size="xs" c="dimmed">
          {t("unmask.groups.hint")}
        </Text>
        {groups.slice((page - 1) * GROUP_PAGE_SIZE, page * GROUP_PAGE_SIZE).map((group) => (
          <UnmaskGroupRow
            key={group.key}
            group={group}
            busy={resolve.isPending}
            spinning={resolve.isPending && resolve.variables?.body.key === group.key}
            onResolve={(body) => resolve.mutate({ body })}
          />
        ))}
        <ListPagination totalPages={totalPages} page={page} onChange={setPage} />
      </Stack>
    </Card>
  );
}

function TagSources() {
  const { t } = useTranslation("nfoReviews");
  const { data } = useQuery(unmaskTagSourcesOptions());
  const items = data?.items ?? [];
  if (items.length === 0) return null;
  return (
    <Card withBorder padding="sm">
      <Stack gap={6}>
        <Text size="sm" fw={600}>
          {t("unmask.tagSources.title")}
        </Text>
        <Text size="xs" c="dimmed">
          {t("unmask.tagSources.hint")}
        </Text>
        <Group gap="xs">
          {items.map((item) => (
            <Badge
              key={item.source}
              size="sm"
              variant={item.excluded ? "outline" : "light"}
              color={item.excluded ? "gray" : "blue"}
            >
              {t("unmask.tagSources.item", {
                source: item.source,
                titles: item.titles,
                categories: item.categories,
              })}
              {item.excluded ? ` · ${t("unmask.tagSources.excluded")}` : ""}
            </Badge>
          ))}
        </Group>
      </Stack>
    </Card>
  );
}

const SORT_FIELDS = ["number", "field"] as const satisfies readonly UnmaskSortField[];

/** 打码还原的依据与人工审定. 给了 ``metadataId`` 时只列这部的全部记录 (影片页用), 否则是审核页的整页列表. */
export function UnmaskReviews({ metadataId }: { metadataId?: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [filter, setFilter] = useUrlEnum("view", FILTERS, "pending");
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);
  const single = metadataId != null;

  const { data, isPending, error, refetch } = useQuery(
    listUnmaskRecordsOptions({
      query: single
        ? { metadata_id: metadataId, offset: 0, limit: 50 }
        : {
            pending_only: filter === "pending",
            offset: (page - 1) * PAGE_SIZE,
            limit: PAGE_SIZE,
            sort: sortBy,
            order,
          },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));

  const resolve = useMutation({
    ...resolveUnmaskRecordMutation(),
    onSuccess: (res) =>
      notifications.show({
        message: res.rescrape_task_id != null ? t("unmask.doneRescrape") : t("unmask.doneNoChange"),
        color: notificationColor(res.rescrape_task_id != null ? "submitted" : "success"),
      }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: listUnmaskRecordsQueryKey() }),
  });
  const decide: Decide = (record, start, masked, action, fill) =>
    resolve.mutate({
      path: { record_id: record.id },
      body: {
        decisions: [{ start, masked, action, fill: action === "fill" ? fill : null }],
      },
    });

  if (single && items.length === 0) {
    if (error != null) return <QueryError error={error} onRetry={() => void refetch()} />;
    return isPending ? null : (
      <Text size="sm" c="dimmed">
        {t("unmask.emptyForTitle")}
      </Text>
    );
  }

  return (
    <ReviewTabLayout
      description={single ? undefined : t("unmask.hint")}
      summary={
        single ? undefined : (
          <Stack gap="sm">
            <UnmaskGroups />
            <TagSources />
          </Stack>
        )
      }
      toggle={
        single ? undefined : (
          <EnumToggle
            options={FILTERS}
            value={filter}
            getLabel={(f) => t(`unmask.filter.${f}`)}
            onChange={(next) => {
              setFilter(next);
            }}
          />
        )
      }
      toolbar={single ? undefined : <RejudgeButton kind="unmask" />}
      loading={isPending}
      error={error}
      onRetry={() => void refetch()}
      empty={items.length === 0}
      emptyMessage={t("unmask.empty")}
      page={page}
      totalPages={single ? 1 : totalPages}
      onPageChange={setPage}
    >
      <Table.ScrollContainer minWidth={900} type="native">
        <Table verticalSpacing="sm">
          <Table.Thead>
            <Table.Tr>
              {!single && (
                <SortableTh
                  field="number"
                  label={t("columns.number")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                  w={170}
                />
              )}
              {single ? (
                <Table.Th w={90}>{t("columns.field")}</Table.Th>
              ) : (
                <SortableTh
                  field="field"
                  label={t("columns.field")}
                  sortBy={sortBy}
                  order={order}
                  onSort={onSort}
                  w={90}
                />
              )}
              <Table.Th>{t("unmask.columns.evidence")}</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((record) => (
              <Table.Tr
                key={record.id}
                id={`review-unmask-${record.id}`}
                style={{ verticalAlign: "top" }}
              >
                {!single && (
                  <Table.Td>
                    <OriginLink
                      kind="meta"
                      id={record.metadata_id}
                      style={{
                        color: "var(--mantine-color-anchor)",
                        fontWeight: 600,
                        fontSize: "var(--mantine-font-size-sm)",
                      }}
                    >
                      {record.number}
                    </OriginLink>
                    {record.title != null && (
                      <Text size="xs" c="dimmed" lineClamp={2}>
                        {record.title}
                      </Text>
                    )}
                  </Table.Td>
                )}
                <Table.Td>
                  <Stack gap={4}>
                    <Badge size="sm" variant="light">
                      {t(`fields.${record.field}`)}
                    </Badge>
                    {record.pending > 0 && (
                      <Badge color={toneColor("warning")} variant="light" size="sm">
                        {t("unmask.pending", { num: record.pending })}
                      </Badge>
                    )}
                  </Stack>
                </Table.Td>
                <Table.Td>
                  <Stack gap={4}>
                    {record.field !== "tags" && <MarkedText record={record} />}
                    {(record.spans ?? []).map((span) => (
                      <SpanRow
                        key={`${span.start}-${span.masked}`}
                        record={record}
                        span={span}
                        decide={decide}
                        busy={resolve.isPending}
                      />
                    ))}
                    {(record.tag_items ?? []).map((item) => (
                      <TagRow
                        key={item.code}
                        record={record}
                        item={item}
                        decide={decide}
                        busy={resolve.isPending}
                      />
                    ))}
                  </Stack>
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </ReviewTabLayout>
  );
}

/** 影片页的打码还原依据卡片: 这部没有还原记录时不显示. */
export function UnmaskEvidenceCard({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("nfoReviews");
  const { data } = useQuery(
    listUnmaskRecordsOptions({ query: { metadata_id: metadataId, offset: 0, limit: 50 } }),
  );
  if ((data?.total ?? 0) === 0) return null;
  return (
    <Card withBorder radius="md" p="md">
      <Text fw={600} mb="sm">
        {t("unmask.cardTitle")}
      </Text>
      <UnmaskReviews metadataId={metadataId} />
    </Card>
  );
}
