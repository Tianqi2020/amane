// (fork) 演员表改动的依据记录 (Q336): 影片详情、演员详情、修改记录页、共演待审共用. 只读.
import {
  Anchor,
  Badge,
  Box,
  Button,
  Card,
  Checkbox,
  Center,
  Collapse,
  Group,
  Loader,
  Popover,
  Select,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  lineageActorCastChangesOptions,
  lineageCastChangesOptions,
} from "@/client/@tanstack/react-query.gen";
import type { CastChangeItem, Certainty, ChangeKind, Reason } from "@/client/types.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { ListPagination } from "@/components/common/list-pagination";
import { OriginLink } from "@/components/common/origin-link";
import { QueryError } from "@/components/common/query-error";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { TaskLogView } from "@/components/log/task-log-view";
import { operatorLabel } from "@/lib/operator-label";
import { type StatusTone, toneColor } from "@/lib/ui-colors";
import {
  useRawSearchValue,
  useSearchUpdater,
  useUrlEnum,
  useUrlFlag,
  useUrlPage,
} from "@/lib/url-state";

const PAGE_SIZE = 50;

export const CAST_REASONS = [
  "multi_source",
  "single_source",
  "official_cast",
  "profile_backed",
  "agreed_cast",
  "costar_adopted",
  "alias_mapped",
  "manual",
  "no_source_lists",
  "male_removed",
  "page_counter",
  "single_source_screened",
  "short_name_held",
  "official_count_held",
  "identity_excluded_source",
  "merged_duplicate",
  "costar_withdrawn",
  "costar_revoked",
  "facet_delete",
  "actor_rename",
  "actor_split",
  "alias_reassign",
  "relink",
  "costar_decided",
  "costar_recomputed",
  "choose_source",
  "nfo_review",
  "merge_entries",
  "unexplained",
  "evidence_lost",
] as const satisfies readonly Reason[];

const CERTAINTIES = ["all", "recorded", "reconstructed", "unknown"] as const satisfies readonly (
  | "all"
  | Certainty
)[];

const CHANGE_TONE: Record<ChangeKind, StatusTone> = {
  added: "success",
  removed: "danger",
  renamed: "progress",
  relinked: "progress",
  costar_status: "neutral",
};

const CERTAINTY_TONE: Record<Certainty, StatusTone> = {
  recorded: "success",
  reconstructed: "warning",
  unknown: "neutral",
};

function when(value: string): string {
  return new Date(value).toLocaleString();
}

const COSTAR_STATUSES = ["pending", "adopted", "source_gone", "revoked", "withdrawn"] as const;

/** 共演记录前后状态的叫法; 没有记录为「—」, 认不出的原样显示. */
export function useCostarStatusLabel() {
  const { t } = useTranslation("lineage");
  return (status: string | null | undefined): string => {
    if (!status) return t("cast.costarStatus.none");
    const known = COSTAR_STATUSES.find((s) => s === status);
    return known ? t(`cast.costarStatus.${known}`) : status;
  };
}

export function ChangeBadge({ change }: { change: ChangeKind }) {
  const { t } = useTranslation("lineage");
  return (
    <Badge size="sm" variant="light" color={toneColor(CHANGE_TONE[change])}>
      {t(`cast.change.${change}`)}
    </Badge>
  );
}

export function CertaintyBadge({ certainty }: { certainty: Certainty }) {
  const { t } = useTranslation("lineage");
  return (
    <Badge size="sm" variant="light" color={toneColor(CERTAINTY_TONE[certainty])}>
      {t(`cast.certainty.${certainty}`)}
    </Badge>
  );
}

function SourceLink({ url, label }: { url: string | null | undefined; label: string }) {
  if (!url)
    return (
      <Text span size="xs">
        {label}
      </Text>
    );
  return (
    <Anchor size="xs" href={url} target="_blank" rel="noreferrer">
      {label}
    </Anchor>
  );
}

/** 一类依据一个小标签, 点开看详情. */
function EvidenceTag({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Popover position="bottom-start" withArrow shadow="md" width={320}>
      <Popover.Target>
        <Button size="compact-xs" variant="light" color={toneColor("neutral")}>
          {label}
        </Button>
      </Popover.Target>
      <Popover.Dropdown>
        <Stack gap={4} style={{ wordBreak: "break-all" }}>
          {children}
        </Stack>
      </Popover.Dropdown>
    </Popover>
  );
}

/** 依据三类 (来源站 / 资料页 / 反证) 和没有留存时查过的地方. */
export function CastEvidenceTags({ item }: { item: CastChangeItem }) {
  const { t } = useTranslation("lineage");
  const listings = item.listings ?? [];
  const pages = item.pages ?? [];
  const counter = item.counter ?? [];
  const searched = item.searched ?? [];
  if (listings.length + pages.length + counter.length + searched.length === 0) {
    return (
      <Text size="xs" c="dimmed">
        —
      </Text>
    );
  }
  return (
    <Group gap={4}>
      {listings.length > 0 && (
        <EvidenceTag label={t("cast.evidence.listings", { n: listings.length })}>
          {listings.map((l, i) => (
            <Text key={i} size="xs">
              <SourceLink url={l.url} label={l.site} /> {l.written}
            </Text>
          ))}
        </EvidenceTag>
      )}
      {pages.length > 0 && (
        <EvidenceTag label={t("cast.evidence.pages", { n: pages.length })}>
          {pages.map((p, i) => (
            <Text key={i} size="xs">
              <SourceLink url={p.url} label={p.site} />
              {p.verdict ? ` · ${p.verdict}` : ""}
              {p.fetched_at ? ` · ${p.fetched_at.slice(0, 10)}` : ""}
            </Text>
          ))}
        </EvidenceTag>
      )}
      {counter.length > 0 && (
        <EvidenceTag label={t("cast.evidence.counter", { n: counter.length })}>
          {counter.map((c, i) => (
            <Box key={i}>
              <SourceLink url={c.url} label={c.site} />
              <Text size="xs">
                {t("cast.evidence.coverage", {
                  low: c.low ?? "?",
                  high: c.high ?? "?",
                  listed: c.listed_count ?? 0,
                })}
              </Text>
              {(c.neighbors ?? []).length > 0 && (
                <Text size="xs">
                  {t("cast.evidence.neighbors", { list: (c.neighbors ?? []).join(", ") })}
                </Text>
              )}
            </Box>
          ))}
        </EvidenceTag>
      )}
      {searched.length > 0 && (
        <EvidenceTag label={t("cast.evidence.searched", { n: searched.length })}>
          {searched.map((s) => (
            <Text key={s} size="xs">
              {s}
            </Text>
          ))}
        </EvidenceTag>
      )}
    </Group>
  );
}

export function CastReason({ item }: { item: CastChangeItem }) {
  const { t } = useTranslation("lineage");
  return (
    <Stack gap={2} style={{ wordBreak: "break-word" }}>
      <Text size="sm">{t(`cast.reason.${item.reason}`)}</Text>
      {item.reason_text && (
        <Text size="xs" c="dimmed">
          {item.reason_text}
        </Text>
      )}
      {(item.reviews ?? []).map((r, i) => (
        <Text key={i} size="xs" c="dimmed">
          {t("cast.review", {
            reviewer: r.reviewer,
            verdict: t(`cast.verdict.${r.verdict}`),
            reason: r.reason,
          })}
        </Text>
      ))}
    </Stack>
  );
}

function CastTriggerInfo({ item }: { item: CastChangeItem }) {
  const { t } = useTranslation("lineage");
  const { t: tUndo } = useTranslation("undo");
  const [logTask, setLogTask] = useState<number | null>(null);
  const trigger = item.triggered_by;
  const taskId = trigger?.task_id ?? item.task_id;
  const operator = trigger?.operator ?? item.decided_by;
  return (
    <Stack gap={2}>
      {trigger && <Text size="xs">{t(`cast.trigger.${trigger.kind}`)}</Text>}
      {taskId != null && (
        <Anchor
          component="button"
          type="button"
          size="xs"
          ta="left"
          onClick={() => setLogTask(taskId)}
        >
          {t("cast.task", { id: taskId })}
        </Anchor>
      )}
      {(trigger?.rule_change_ids ?? []).length > 0 && (
        <Text size="xs" c="dimmed">
          {t("cast.rules", { list: (trigger?.rule_change_ids ?? []).join(", ") })}
        </Text>
      )}
      {operator && (
        <Text size="xs" c="dimmed">
          {operatorLabel(tUndo, operator)}
        </Text>
      )}
      {trigger?.approval && (
        <Text size="xs" c="dimmed">
          {t("cast.approval", { text: trigger.approval })}
        </Text>
      )}
      {logTask != null && (
        <FormModal
          opened
          onClose={() => setLogTask(null)}
          title={t("cast.task", { id: logTask })}
          cancelLabel={t("cast.close")}
        >
          <TaskLogView taskId={logTask} height={360} />
        </FormModal>
      )}
    </Stack>
  );
}

/** 一批改动记录; `showFilm` 时带影片列 (演员页、总表). */
export function CastChangesTable({
  items,
  showFilm = false,
}: {
  items: CastChangeItem[];
  showFilm?: boolean;
}) {
  const { t } = useTranslation("lineage");
  const statusLabel = useCostarStatusLabel();
  return (
    <Table.ScrollContainer minWidth={showFilm ? 900 : 720} type="native">
      <Table withRowBorders verticalSpacing={6} fz="sm">
        <Table.Thead>
          <Table.Tr>
            <Table.Th>{t("cast.col.time")}</Table.Th>
            {showFilm && <Table.Th>{t("cast.col.film")}</Table.Th>}
            <Table.Th>{t("cast.col.change")}</Table.Th>
            <Table.Th>{t("cast.col.person")}</Table.Th>
            <Table.Th>{t("cast.col.reason")}</Table.Th>
            <Table.Th>{t("cast.col.evidence")}</Table.Th>
            <Table.Th>{t("cast.col.trigger")}</Table.Th>
            <Table.Th>{t("cast.col.certainty")}</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {items.map((item) => (
            <Table.Tr key={item.id}>
              <Table.Td>
                <Text size="xs">
                  {item.occurred_after ? `${when(item.occurred_after)} ~ ` : ""}
                  {when(item.occurred_at)}
                </Text>
                {!item.current && (
                  <Text size="xs" c="dimmed">
                    {t("cast.superseded")}
                  </Text>
                )}
              </Table.Td>
              {showFilm && (
                <Table.Td style={{ maxWidth: 240, minWidth: 96 }}>
                  {item.metadata_id != null ? (
                    <OriginLink kind="meta" id={item.metadata_id} style={{ whiteSpace: "nowrap" }}>
                      {item.number}
                    </OriginLink>
                  ) : (
                    item.number
                  )}
                  {item.title && (
                    <Text size="xs" c="dimmed" lineClamp={2}>
                      {item.title}
                    </Text>
                  )}
                </Table.Td>
              )}
              <Table.Td style={{ minWidth: 96 }}>
                <ChangeBadge change={item.change} />
              </Table.Td>
              <Table.Td>
                <Text size="sm" span>
                  {item.person_before && item.person_before !== item.person
                    ? `${item.person_before} → `
                    : ""}
                </Text>
                {item.actor_id != null ? (
                  <OriginLink kind="actor" id={item.actor_id}>
                    {item.person}
                  </OriginLink>
                ) : (
                  <Text size="sm" span>
                    {item.person}
                  </Text>
                )}
                {item.costar && (
                  <Text size="xs" c="dimmed">
                    {statusLabel(item.costar.status_before)} →{" "}
                    {statusLabel(item.costar.status_after)}
                  </Text>
                )}
              </Table.Td>
              <Table.Td style={{ maxWidth: 320 }}>
                <CastReason item={item} />
              </Table.Td>
              <Table.Td>
                <CastEvidenceTags item={item} />
              </Table.Td>
              <Table.Td>
                <CastTriggerInfo item={item} />
              </Table.Td>
              <Table.Td>
                <CertaintyBadge certainty={item.certainty} />
              </Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

/** 可折叠的卡片标题行 (和「字段来源」一样的样子). */
export function CastSection({ title, children }: { title: string; children: ReactNode }) {
  const { t } = useTranslation("lineage");
  const [open, setOpen] = useState(false);
  return (
    <>
      <Group
        justify="space-between"
        style={{ cursor: "pointer" }}
        onClick={() => setOpen((v) => !v)}
      >
        <Title order={5}>{title}</Title>
        <Text size="sm" c="dimmed">
          {open ? t("panel.hide") : t("panel.show")}
        </Text>
      </Group>
      <Collapse expanded={open}>
        <Box mt="sm">{children}</Box>
      </Collapse>
    </>
  );
}

/** 演员详情「作品表改动」: 没有记录时不显示. */
export function ActorCastChanges({ actorId }: { actorId: number }) {
  const { t } = useTranslation("lineage");
  const [page, setPage] = useState(1);
  const { data } = useQuery({
    ...lineageActorCastChangesOptions({
      path: { actor_id: actorId },
      query: { page, page_size: PAGE_SIZE },
    }),
    placeholderData: keepPreviousData,
    retry: false,
  });
  if (!data || data.total === 0) return null;
  return (
    <Card withBorder radius="md" p="md">
      <CastSection title={t("cast.actorTitle", { n: data.total })}>
        <Stack gap="sm">
          <CastChangesTable items={data.items} showFilm />
          <ListPagination
            totalPages={Math.ceil(data.total / PAGE_SIZE)}
            page={page}
            onChange={setPage}
          />
        </Stack>
      </CastSection>
    </Card>
  );
}

/** 「日志与数据 › 修改记录 › 演员表改动」: 全库最近的改动, 按原因、可信度、是否对不上筛选; 筛选进地址. */
export function CastChangesPanel() {
  const { t } = useTranslation("lineage");
  const rawReason = useRawSearchValue("reason");
  const reason = CAST_REASONS.find((r) => r === rawReason) ?? null;
  const [certainty, setCertainty] = useUrlEnum("certainty", CERTAINTIES, "all");
  const [unexplained, setUnexplained] = useUrlFlag("unexplained");
  const [page, setPage] = useUrlPage();
  const update = useSearchUpdater();
  const list = useQuery({
    ...lineageCastChangesOptions({
      query: {
        reasons: reason ? [reason] : undefined,
        certainties: certainty === "all" ? undefined : [certainty],
        unexplained_only: unexplained || undefined,
        page,
        page_size: PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  const total = list.data?.total ?? 0;
  const filtered = reason !== null || certainty !== "all" || unexplained;
  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Group gap="sm" wrap="wrap">
            {list.data != null ? (
              <Text size="sm" c="dimmed">
                {t("cast.total", { total })}
              </Text>
            ) : null}
            <Select
              aria-label={t("cast.col.reason")}
              placeholder={t("cast.allReasons")}
              clearable
              searchable
              w={240}
              value={reason}
              onChange={(v) => update({ reason: v ?? undefined, page: undefined })}
              data={CAST_REASONS.map((r) => ({ value: r, label: t(`cast.reason.${r}`) }))}
            />
            <EnumToggle
              options={CERTAINTIES}
              value={certainty}
              getLabel={(v) => (v === "all" ? t("cast.allCertainties") : t(`cast.certainty.${v}`))}
              onChange={setCertainty}
            />
            <Checkbox
              label={t("cast.unexplainedOnly")}
              checked={unexplained}
              onChange={(e) => {
                setUnexplained(e.currentTarget.checked);
                update({ page: undefined });
              }}
            />
          </Group>
        }
      />
      {list.error != null ? (
        <QueryError error={list.error} onRetry={() => void list.refetch()} />
      ) : null}
      {list.isPending ? (
        <Center py="xl">
          <Loader size="sm" />
        </Center>
      ) : null}
      {list.data?.items.length === 0 ? (
        filtered ? (
          <EmptyState
            variant="filtered"
            onClearFilters={() =>
              update({
                reason: undefined,
                certainty: undefined,
                unexplained: undefined,
                page: undefined,
              })
            }
          />
        ) : (
          <EmptyState message={t("cast.empty")} />
        )
      ) : null}
      {(list.data?.items.length ?? 0) > 0 ? (
        <CastChangesTable items={list.data?.items ?? []} showFilm />
      ) : null}
      <ListPagination totalPages={Math.ceil(total / PAGE_SIZE)} page={page} onChange={setPage} />
    </Stack>
  );
}
