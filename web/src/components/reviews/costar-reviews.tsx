import { Badge, Button, Card, Group, Stack, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useUrlEnum, useUrlPage, useUrlSort } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  adoptCostarRecordMutation,
  listCostarGroupsOptions,
  listCostarGroupsQueryKey,
  listCostarRecordsOptions,
  listCostarRecordsQueryKey,
  revokeCostarRecordMutation,
  unrevokeCostarRecordMutation,
} from "@/client/@tanstack/react-query.gen";
import { decideCostarGroup } from "@/client/sdk.gen";
import type { CostarGroup, CostarItem, CostarSortField } from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListPagination } from "@/components/common/list-pagination";
import { QueryError } from "@/components/common/query-error";
import { SortableTh } from "@/components/common/sortable-th";
import { ExpandableFilms } from "@/components/reviews/expandable-films";
import { CostarEvidence } from "@/components/reviews/costar-evidence";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { ReviewSuggestButtons } from "@/components/reviews/review-suggest-buttons";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { useUndoToast, withUndoBatch } from "@/lib/undo-toast";
import { extractErrorMessage } from "@/lib/api-error";
import { OriginLink } from "@/components/common/origin-link";

const PAGE_SIZE = 50;
const GROUP_PAGE_SIZE = 20;
const GROUP_FILM_LINKS = 8;
const STATUSES = ["pending", "adopted", "sourceGone", "revoked", "withdrawn"] as const;
const STATUS_VALUE = {
  pending: "pending",
  adopted: "adopted",
  sourceGone: "source_gone",
  revoked: "revoked",
  withdrawn: "withdrawn",
} as const;

/** 待审共演按演员归组: 一个名字一个操作, 同名所有待审记录一起采纳或驳回. */
export function CostarGroups() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const showUndo = useUndoToast();
  const { data, error, refetch } = useQuery(listCostarGroupsOptions());
  const [page, setPage] = useState(1);
  const decide = useMutation({
    mutationFn: (options: Parameters<typeof decideCostarGroup>[0]) =>
      withUndoBatch(decideCostarGroup({ ...options, throwOnError: true })),
    onSuccess: (res) => {
      const skipped = res.skipped?.length ?? 0;
      showUndo(
        skipped > 0
          ? t("costars.groups.doneSkipped", { num: res.records, skipped })
          : t("costars.groups.done", { num: res.records }),
        skipped > 0 ? "yellow" : "teal",
        res.undoBatch,
      );
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: listCostarGroupsQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listCostarRecordsQueryKey() });
    },
  });
  const groups = (data?.items ?? []).filter((g) => g.count > 1);
  if (error != null && groups.length === 0) {
    return <QueryError error={error} onRetry={() => void refetch()} />;
  }
  if (groups.length === 0) return null;
  const totalPages = Math.ceil(groups.length / GROUP_PAGE_SIZE);
  // 只处理这一组此刻列出的记录: 列表刷新后新进的待审不会被带上.
  const decideGroup = (group: CostarGroup, action: "adopt" | "revoke") =>
    decide.mutate({
      body: { name: group.name, action, record_ids: group.films.map((film) => film.record_id) },
    });
  // 只让被点的那一组转圈.
  const pendingName = decide.isPending ? decide.variables?.body.name : undefined;
  return (
    <Card withBorder padding="sm">
      <Stack gap={6}>
        <Text size="sm" fw={600}>
          {t("costars.groups.title", { num: groups.length })}
        </Text>
        <Text size="xs" c="dimmed">
          {t("costars.groups.hint")}
        </Text>
        {groups.slice((page - 1) * GROUP_PAGE_SIZE, page * GROUP_PAGE_SIZE).map((group) => (
          <Group
            key={group.name}
            gap={6}
            py={4}
            wrap="wrap"
            style={{ borderTop: "1px solid var(--mantine-color-default-border)" }}
          >
            <Text size="sm" fw={600}>
              {group.name}
            </Text>
            <Badge size="sm" variant="light" color="gray">
              {t("costars.groups.count", { num: group.count })}
            </Badge>
            <Button
              size="compact-xs"
              variant="default"
              loading={pendingName === group.name}
              disabled={decide.isPending}
              onClick={() => decideGroup(group, "adopt")}
            >
              {t("costars.groups.adoptAll")}
            </Button>
            <Button
              size="compact-xs"
              variant="subtle"
              color="gray"
              loading={pendingName === group.name}
              disabled={decide.isPending}
              onClick={() => decideGroup(group, "revoke")}
            >
              {t("costars.groups.revokeAll")}
            </Button>
            <Group gap={4}>
              <ExpandableFilms
                films={group.films}
                limit={GROUP_FILM_LINKS}
                render={(film) => (
                  <OriginLink
                    key={film.record_id}
                    kind="meta"
                    id={film.metadata_id}
                    style={{
                      color: "var(--mantine-color-anchor)",
                      fontSize: "var(--mantine-font-size-xs)",
                    }}
                  >
                    {film.number}
                  </OriginLink>
                )}
              />
            </Group>
          </Group>
        ))}
        <ListPagination totalPages={totalPages} page={page} onChange={setPage} />
      </Stack>
    </Card>
  );
}

/** 待审条数 (标签页徽标用). */
export function useCostarPendingCount(): number {
  const { data } = useQuery(
    listCostarRecordsOptions({ query: { status: "pending", offset: 0, limit: 1 } }),
  );
  return data?.total ?? 0;
}

const SORT_FIELDS = [
  "number",
  "name",
  "sources",
  "reason",
] as const satisfies readonly CostarSortField[];

/** 共演待审: 名单不空时漏掉的共演里, 只有一个独立来源列了、或身份定不下的, 逐条采纳或驳回. */
export function CostarReviews({ film }: { film?: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [status, setStatus] = useUrlEnum("status", STATUSES, "pending");
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);

  const { data, isPending, error, refetch } = useQuery(
    listCostarRecordsOptions({
      query: {
        status: STATUS_VALUE[status],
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

  const options = {
    onSuccess: () => notifications.show({ message: t("costars.done"), color: "teal" }),
    onError: (err: unknown) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: listCostarRecordsQueryKey(),
      }),
  };
  const adopt = useMutation({ ...adoptCostarRecordMutation(), ...options });
  const revoke = useMutation({ ...revokeCostarRecordMutation(), ...options });
  const unrevoke = useMutation({ ...unrevokeCostarRecordMutation(), ...options });
  const busy = adopt.isPending || revoke.isPending || unrevoke.isPending;

  function actions(item: CostarItem) {
    const path = { record_id: item.id };
    if (item.status === "withdrawn") {
      return (
        <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
          <RejudgeNote kind="costar" rowId={item.id} />
          <Button
            size="compact-xs"
            variant="light"
            disabled={busy}
            onClick={() => adopt.mutate({ path })}
          >
            {t("costars.actions.adopt")}
          </Button>
        </Group>
      );
    }
    if (item.status === "revoked") {
      return (
        <Button
          size="compact-xs"
          variant="light"
          disabled={busy}
          onClick={() => unrevoke.mutate({ path })}
        >
          {t("costars.actions.unrevoke")}
        </Button>
      );
    }
    return (
      <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
        {item.status === "pending" && (
          <Button
            size="compact-xs"
            variant="light"
            disabled={busy}
            onClick={() => adopt.mutate({ path })}
          >
            {t("costars.actions.adopt")}
          </Button>
        )}
        <Button
          size="compact-xs"
          variant="default"
          disabled={busy}
          onClick={() => revoke.mutate({ path })}
        >
          {item.status === "pending" ? t("costars.actions.reject") : t("costars.actions.revoke")}
        </Button>
      </Group>
    );
  }

  return (
    <ReviewTabLayout
      description={t("costars.hint")}
      summary={film == null && status === "pending" ? <CostarGroups /> : undefined}
      toggle={
        <EnumToggle
          options={STATUSES}
          value={status}
          getLabel={(s) => t(`costars.status.${s}`)}
          onChange={(next) => {
            setStatus(next);
          }}
        />
      }
      toolbar={
        status === "pending" ? (
          <Group gap="xs">
            <ReviewSuggestButtons
              kind="costar"
              onChanged={() => {
                void queryClient.invalidateQueries({ queryKey: listCostarGroupsQueryKey() });
                void queryClient.invalidateQueries({ queryKey: listCostarRecordsQueryKey() });
              }}
            />
            <RejudgeButton
              kind="costar"
              metadataIds={film != null ? [film] : undefined}
              scope={film != null ? "film" : "all"}
            />
          </Group>
        ) : undefined
      }
      loading={isPending}
      error={error}
      onRetry={() => void refetch()}
      empty={items.length === 0}
      emptyMessage={t("costars.empty")}
      page={page}
      totalPages={totalPages}
      onPageChange={setPage}
    >
      <Table.ScrollContainer minWidth={800} type="native">
        <Table verticalSpacing="sm" highlightOnHover>
          <Table.Thead>
            <Table.Tr>
              <SortableTh
                field="number"
                label={t("columns.number")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
                w={170}
              />
              <SortableTh
                field="name"
                label={t("costars.columns.name")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
                w={200}
              />
              <SortableTh
                field="sources"
                label={t("costars.columns.sources")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
              />
              <SortableTh
                field="reason"
                label={t("costars.columns.reason")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
                w={220}
              />
              <Table.Th w={200}>{t("columns.actions")}</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((item) => (
              <Table.Tr key={item.id} id={`review-costars-${item.id}`}>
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
                  <Text size="sm" fw={600}>
                    {item.name}
                  </Text>
                </Table.Td>
                <Table.Td>
                  <Group gap={4}>
                    {(item.sources ?? []).map((s) => (
                      <Badge key={s} variant="light" size="sm">
                        {s}
                      </Badge>
                    ))}
                  </Group>
                </Table.Td>
                <Table.Td>
                  <Text size="sm">
                    {item.reason != null ? t(`costars.reason.${item.reason}`) : "—"}
                  </Text>
                  {item.basis != null && (
                    <Text size="xs" c="dimmed">
                      {item.basis}
                    </Text>
                  )}
                  <CostarEvidence item={item} />
                </Table.Td>
                <Table.Td>{actions(item)}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </ReviewTabLayout>
  );
}
