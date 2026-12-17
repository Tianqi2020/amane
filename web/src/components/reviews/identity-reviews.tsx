import { Badge, Button, Checkbox, Group, Stack, Table, Text, Tooltip } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ParseKeys } from "i18next";
import { useState } from "react";
import { useUrlEnum, useUrlPage, useUrlSort } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import {
  listIdentityReviewsOptions,
  listIdentityReviewsQueryKey,
  resolveIdentityReviewMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  IdentityAction,
  IdentityDifference,
  IdentityResolution,
  IdentityReviewItem,
  IdentityReviewSortField,
  IdentityReviewStatus,
  IdentityVerdict,
} from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { SortableTh } from "@/components/common/sortable-th";
import { RejudgeButton } from "@/components/reviews/rejudge-button";
import { RejudgeNote } from "@/components/reviews/rejudge-note";
import { ReviewTabLayout } from "@/components/reviews/review-tab-layout";
import { RetryToolbar } from "@/components/reviews/retry-toolbar";
import { useReviewRetry } from "@/components/reviews/use-review-retry";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { invalidateTaskGroupQueries } from "@/lib/connection";
import { toneColor } from "@/lib/ui-colors";
import { OriginLink } from "@/components/common/origin-link";

const PAGE_SIZE = 50;
const STATUSES = ["pending", "resolved"] as const satisfies readonly IdentityReviewStatus[];

const STATUS_I18N_KEY = exhaustiveRecord<IdentityReviewStatus>()({
  pending: "identity.status.pending",
  resolved: "identity.status.resolved",
} as const satisfies Record<IdentityReviewStatus, ParseKeys<"nfoReviews">>);

const RESOLUTION_I18N_KEY = exhaustiveRecord<IdentityResolution>()({
  confirmed: "identity.resolution.confirmed",
  nfo: "identity.resolution.nfo",
  online: "identity.resolution.online",
  recheck_passed: "identity.resolution.recheck_passed",
} as const satisfies Record<IdentityResolution, ParseKeys<"nfoReviews">>);

const VERDICT_I18N_KEY = exhaustiveRecord<IdentityVerdict>()({
  no: "identity.verdict.no",
  undecided: "identity.verdict.undecided",
  low_confidence: "identity.verdict.low_confidence",
  unavailable: "identity.verdict.unavailable",
  duration: "identity.verdict.duration",
} as const satisfies Record<IdentityVerdict, ParseKeys<"nfoReviews">>);

/** 与后端 `enums.FAILURE_REASON_PREFIX` 一致: 请求失败写下的理由前缀. */
const FAILURE_REASON_PREFIX = "裁决请求失败：";

const DASH = "—";

function show(value: IdentityDifference["nfo"]): string {
  if (value == null) return DASH;
  return Array.isArray(value) ? value.join(", ") : String(value);
}

const SORT_FIELDS = [
  "number",
  "path",
  "differences",
  "verdict",
] as const satisfies readonly IdentityReviewSortField[];

/** 身份审核: 旧 NFO 与网上差别很大、没能确认视频是不是刮到的这部片而被搁置整理的文件. */
export function IdentityReviews() {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const [status, setStatus] = useUrlEnum("status", STATUSES, "pending");
  const [page, setPage] = useUrlPage();
  const { sortBy, order, onSort } = useUrlSort(SORT_FIELDS);
  const [selected, setSelected] = useState<ReadonlySet<number>>(new Set());
  const retry = useReviewRetry();

  const { data, isLoading } = useQuery(
    listIdentityReviewsOptions({
      query: { status, offset: (page - 1) * PAGE_SIZE, limit: PAGE_SIZE, sort: sortBy, order },
    }),
  );
  const items = data?.items ?? [];
  const totalPages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE));
  const canRetry = status === "pending";
  const allOnPage = items.length > 0 && items.every((i) => selected.has(i.id));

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
    ...resolveIdentityReviewMutation(),
    onSuccess: (res, vars) => {
      if (vars.body.action === "rejudge") {
        notifications.show({ message: t("identity.rejudged"), color: "teal" });
        return;
      }
      notifications.show({ message: t("identity.confirmed"), color: "teal" });
      if (res.organize_ready) {
        notifications.show({ message: t("identity.readyToOrganize"), color: "blue" });
      }
      if (res.organize_task_ids.length > 0) {
        notifications.show({
          message: t("organizeQueued", { num: res.organize_task_ids.length }),
          color: "blue",
        });
      }
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
    onSettled: () => {
      invalidateTaskGroupQueries(queryClient);
      return queryClient.invalidateQueries({ queryKey: listIdentityReviewsQueryKey() });
    },
  });

  return (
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
      belowToolbar={
        canRetry && (
          <RetryToolbar
            retry={retry}
            kind="identity"
            selected={[...selected]}
            onAccepted={() => setSelected(new Set())}
            extra={<RejudgeButton kind="identity" />}
          />
        )
      }
      empty={items.length === 0 && !isLoading}
      emptyMessage={t("identity.empty")}
      page={page}
      totalPages={totalPages}
      onPageChange={setPage}
    >
      <Table.ScrollContainer minWidth={900} type="native">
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
                onSort={onSort}
                w={170}
              />
              <SortableTh
                field="path"
                label={t("identity.columns.path")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
                w={260}
              />
              <SortableTh
                field="differences"
                label={t("identity.columns.differences")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
              />
              <SortableTh
                field="verdict"
                label={t("identity.columns.verdict")}
                sortBy={sortBy}
                order={order}
                onSort={onSort}
                w={220}
              />
              <Table.Th w={status === "pending" ? 300 : 160}>{t("columns.actions")}</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((item) => (
              <ReviewRow
                key={item.id}
                item={item}
                busy={resolve.isPending || retry.isBusyIdentity(item.id)}
                selectable={canRetry}
                selected={selected.has(item.id)}
                onSelect={(on) => toggle(item.id, on)}
                retrying={retry.isBusyIdentity(item.id)}
                retryDisabled={retry.submitting}
                onRetry={() => retry.retry({ identity_review_ids: [item.id] })}
                onAction={(action) =>
                  resolve.mutate({
                    path: { review_id: item.id },
                    body: { action, decided_by: "ui" },
                  })
                }
              />
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </ReviewTabLayout>
  );
}

/** 片长不符: 标称片长 (差异里的 nfo 位) 与实际片长 (online 位), 单位都是分钟; 文案按界面语言拼. */
function DurationDifference({ item }: { item: IdentityReviewItem }) {
  const { t } = useTranslation("nfoReviews");
  const diff = item.differences.find((d) => d.field === "runtime");
  return (
    <Stack gap={2}>
      <Text size="sm">
        {t("identity.durationMismatch", {
          expected: show(diff?.nfo ?? null),
          actual: show(diff?.online ?? null),
        })}
      </Text>
      {item.mgs_edition != null && (
        <Group gap="xs" wrap="wrap">
          {item.mgs_edition.matched && (
            <Badge size="sm" variant="light" color={toneColor("success")}>
              {t("identity.mgsEdition.badge")}
            </Badge>
          )}
          <Text size="sm">
            {t(
              item.mgs_edition.matched
                ? "identity.mgsEdition.matched"
                : "identity.mgsEdition.unmatched",
              { runtime: item.mgs_edition.runtime },
            )}
          </Text>
        </Group>
      )}
      {item.duration_gap != null && (
        <Text size="sm">
          {t(
            item.duration_gap.kind === "likely_extra"
              ? "identity.durationGap.likelyExtra"
              : "identity.durationGap.likelyTrimmed",
            { minutes: item.duration_gap.minutes },
          )}
        </Text>
      )}
      <Text size="xs" c="dimmed">
        {t("identity.durationHint")}
      </Text>
    </Stack>
  );
}

function ReviewRow({
  item,
  busy,
  onAction,
  selectable,
  selected,
  onSelect,
  retrying,
  retryDisabled,
  onRetry,
}: {
  item: IdentityReviewItem;
  busy: boolean;
  onAction: (action: IdentityAction) => void;
  selectable: boolean;
  selected: boolean;
  onSelect: (on: boolean) => void;
  retrying: boolean;
  retryDisabled: boolean;
  onRetry: () => void;
}) {
  const { t } = useTranslation("nfoReviews");
  return (
    <Table.Tr>
      {selectable && (
        <Table.Td>
          <Checkbox
            size="xs"
            aria-label={t("retry.select")}
            checked={selected}
            onChange={(e) => onSelect(e.currentTarget.checked)}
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
        <Text size="sm" style={{ wordBreak: "break-all" }}>
          {item.path}
        </Text>
        {item.file_duration != null && (
          <Text size="xs" c="dimmed">
            {t("identity.fileDuration", { minutes: Math.round(item.file_duration / 60) })}
          </Text>
        )}
      </Table.Td>
      <Table.Td>
        {item.kind === "duration" ? (
          <DurationDifference item={item} />
        ) : (
          <>
            {item.differences.some((d) => d.site != null) && (
              <Text size="xs" c="dimmed">
                {t("identity.sourceNote")}
              </Text>
            )}
            <Table withRowBorders={false} verticalSpacing={2} horizontalSpacing="xs">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th />
                  <Table.Th>{t("columns.nfo")}</Table.Th>
                  <Table.Th>{t("columns.online")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {item.differences.map((d) => (
                  <Table.Tr key={`${d.field}:${d.site ?? ""}`}>
                    <Table.Td>
                      <Text size="xs">
                        {d.site != null
                          ? t("identity.siteField", { field: t(`fields.${d.field}`), site: d.site })
                          : t(`fields.${d.field}`)}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="xs" style={{ wordBreak: "break-word" }}>
                        {show(d.nfo)}
                      </Text>
                    </Table.Td>
                    <Table.Td>
                      <Text size="xs" style={{ wordBreak: "break-word" }}>
                        {show(d.online)}
                      </Text>
                    </Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </>
        )}
      </Table.Td>
      <Table.Td>
        <Stack gap={2}>
          {item.verdict != null && (
            <Badge size="sm" variant="light" color={toneColor("warning")}>
              {item.difference_reasons.length === 1 &&
              item.difference_reasons[0] === "source_conflict"
                ? t("identity.sourceConflict")
                : item.difference_reasons.length === 1 &&
                    item.difference_reasons[0] === "witness_conflict"
                  ? t("identity.witnessConflict")
                  : item.difference_reasons.length === 1 &&
                      item.difference_reasons[0] === "witness_override"
                    ? t("identity.witnessOverride")
                    : item.verdict === "unavailable" &&
                        item.reason.startsWith(FAILURE_REASON_PREFIX)
                      ? t("identity.requestFailed")
                      : t(VERDICT_I18N_KEY[item.verdict])}
            </Badge>
          )}
          {item.difference_reasons.length > 1 &&
            item.difference_reasons.includes("source_conflict") && (
              <Badge size="sm" variant="outline" color={toneColor("warning")}>
                {t("identity.sourceConflictTag")}
              </Badge>
            )}
          {item.difference_reasons.length > 1 &&
            item.difference_reasons.includes("witness_conflict") && (
              <Badge size="sm" variant="outline" color={toneColor("warning")}>
                {t("identity.witnessConflictTag")}
              </Badge>
            )}
          {item.difference_reasons.length > 1 &&
            item.difference_reasons.includes("witness_override") && (
              <Badge size="sm" variant="outline" color={toneColor("warning")}>
                {t("identity.witnessOverrideTag")}
              </Badge>
            )}
          {item.confidence != null && (
            <Text size="xs" c="dimmed">
              {t("confidence", { value: item.confidence.toFixed(2) })}
            </Text>
          )}
          {item.reason !== "" && item.kind !== "duration" && (
            <Text size="xs" c="dimmed" style={{ wordBreak: "break-word" }}>
              {item.reason}
            </Text>
          )}
        </Stack>
      </Table.Td>
      <Table.Td>
        {item.status === "pending" ? (
          <Stack gap={4}>
            <Group gap={4} wrap="nowrap" style={{ flexShrink: 0 }}>
              {item.kind !== "duration" && (
                <>
                  <Tooltip label={t("identity.actionHints.nfo")}>
                    <span style={{ display: "inline-flex" }}>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={busy}
                        onClick={() => onAction("nfo")}
                      >
                        {t("identity.actions.nfo")}
                      </Button>
                    </span>
                  </Tooltip>
                  <Tooltip label={t("identity.actionHints.online")}>
                    <span style={{ display: "inline-flex" }}>
                      <Button
                        size="compact-xs"
                        variant="light"
                        disabled={busy}
                        onClick={() => onAction("online")}
                      >
                        {t("identity.actions.online")}
                      </Button>
                    </span>
                  </Tooltip>
                </>
              )}
              <Tooltip
                label={t("identity.actionHints.release")}
                disabled={item.kind === "duration"}
              >
                <span style={{ display: "inline-flex" }}>
                  <Button
                    size="compact-xs"
                    variant="light"
                    disabled={busy}
                    onClick={() => onAction("same")}
                  >
                    {item.kind !== "duration"
                      ? t("identity.actions.release")
                      : t("identity.actions.same")}
                  </Button>
                </span>
              </Tooltip>
              <Button
                size="compact-xs"
                variant="default"
                onClick={() =>
                  notifications.show({ message: t("identity.differentHint"), color: "blue" })
                }
              >
                {t("identity.actions.different")}
              </Button>
              {item.kind !== "duration" && (
                <Button
                  size="compact-xs"
                  variant="subtle"
                  loading={retrying}
                  disabled={retryDisabled}
                  onClick={onRetry}
                >
                  {retrying ? t("retry.retrying") : t("retry.button")}
                </Button>
              )}
            </Group>
          </Stack>
        ) : (
          item.resolution != null && (
            <Stack gap={4}>
              <Badge size="sm" variant="light">
                {t(RESOLUTION_I18N_KEY[item.resolution])}
              </Badge>
              {item.resolution === "recheck_passed" && (
                <RejudgeNote kind="identity" rowId={item.id} />
              )}
              {item.resolution === "confirmed" && item.kind === "nfo" && (
                <Tooltip label={t("identity.actionHints.rejudge")}>
                  <span style={{ display: "inline-flex" }}>
                    <Button
                      size="compact-xs"
                      variant="default"
                      disabled={busy}
                      onClick={async () => {
                        const ok = await confirm({
                          title: t("identity.rejudgeConfirm.title"),
                          message: t("identity.rejudgeConfirm.message", { number: item.number }),
                          confirmLabel: t("identity.actions.rejudge"),
                          danger: false,
                        });
                        if (ok) onAction("rejudge");
                      }}
                    >
                      {t("identity.actions.rejudge")}
                    </Button>
                  </span>
                </Tooltip>
              )}
              {item.resolution === "online" && (
                <Tooltip label={t("identity.actionHints.undo")}>
                  <span style={{ display: "inline-flex" }}>
                    <Button
                      size="compact-xs"
                      variant="default"
                      disabled={busy}
                      onClick={() => onAction("undo")}
                    >
                      {t("identity.actions.undo")}
                    </Button>
                  </span>
                </Tooltip>
              )}
            </Stack>
          )
        )}
      </Table.Td>
    </Table.Tr>
  );
}
