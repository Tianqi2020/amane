// (fork) 「115 网盘 › 原版核实」: 每份原档核实到哪一步, 有问题的在这里处理.
import {
  Badge,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Menu,
  Select,
  Stack,
  Table,
  Text,
  TextInput,
  Tooltip,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import {
  IconAlertTriangle,
  IconArrowBackUp,
  IconBan,
  IconCheck,
  IconDots,
  IconFileInfo,
  IconFilter,
  IconHash,
  IconRefresh,
  IconSearch,
  IconTableExport,
} from "@tabler/icons-react";
import { keepPreviousData, useMutation, useQuery } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { cloud115RepackOriginalsOptions } from "@/client/@tanstack/react-query.gen";
import { cloud115RepackOriginalsCsv } from "@/client/sdk.gen";
import type {
  Cloud115OriginalItem,
  Cloud115OriginalProblem,
  Cloud115OriginalStatus,
} from "@/client/types.gen";
import { BrowseFilterPanel, BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListToolbar } from "@/components/common/list-toolbar";
import { SelectionBar } from "@/components/common/selection-bar";
import { SortableTh } from "@/components/common/sortable-th";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { CLOUD115_ORIGINAL_PROBLEMS, CLOUD115_ORIGINAL_STATUSES } from "@/lib/exhaustive-maps";
import { notificationColor, toneColor, type StatusTone } from "@/lib/ui-colors";
import { useRawSearchValue, useSearchUpdater, useUrlPage } from "@/lib/url-state";
import { formatFileSize, partLabel } from "@/lib/utils";
import { formatTime } from "./format";
import { KeyHolds } from "./key-holds";
import { notCompared, OriginalDetails, OriginalNumberModal, videoFacts } from "./original-details";
import { QueryError } from "@/components/common/query-error";
import { RepackCard } from "./repack-card";
import { REPACK_POLL_MS, useRepackActions, useRepackStatus } from "./use-repack";
import { useOriginalsSort } from "./originals-sort";

const PAGE_SIZE = 50;
const NOTHING: ReadonlySet<number> = new Set();
const VIEWS = ["all", ...CLOUD115_ORIGINAL_STATUSES] as const;

const TONE: Record<Cloud115OriginalStatus, StatusTone> = {
  pending: "neutral",
  working: "progress",
  verified: "success",
  packed: "progress",
  problem: "danger",
  ignored: "neutral",
};

/** 番号填对就能往下做的问题. */
const NUMBER_PROBLEMS: readonly Cloud115OriginalProblem[] = ["no_number", "number_mismatch"];

const idsOf = (items: Cloud115OriginalItem[]) => items.map((item) => item.id);

export function Cloud115OriginalsTab() {
  const { t } = useTranslation("cloud115");
  const narrow = useNarrowViewport();
  const patch = useSearchUpdater();
  const status = useRepackStatus();
  const [page, setPage] = useUrlPage();
  const rawStatus = useRawSearchValue("status");
  const view = CLOUD115_ORIGINAL_STATUSES.find((item) => item === rawStatus);
  const rawProblem = useRawSearchValue("problem");
  const problem = CLOUD115_ORIGINAL_PROBLEMS.find((item) => item === rawProblem);
  const rawText = useRawSearchValue("q");
  const text = typeof rawText === "string" ? rawText : "";
  const [search] = useDebouncedValue(text.trim(), 300);
  const sort = useOriginalsSort();
  // 勾选只对当时看着的那一页有效: 换页、换筛选、换排序后重新选
  const shown = [page, view, problem, search, sort.sortBy, sort.order].join("\n");
  const [selection, setSelection] = useState({ shown, ids: NOTHING });
  const chosen = selection.shown === shown ? selection.ids : NOTHING;
  const [opened, setOpened] = useState<Cloud115OriginalItem | null>(null);
  const [numbering, setNumbering] = useState<Cloud115OriginalItem | null>(null);
  const actions = useRepackActions();

  const filter = { status: view, problem, text: search || undefined };
  const query = useQuery({
    ...cloud115RepackOriginalsOptions({
      query: {
        ...filter,
        sort: sort.sortBy,
        order: sort.order,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
    refetchInterval: status.data?.running ? REPACK_POLL_MS : false,
  });
  const data = query.data;
  const narrowed = problem !== undefined || text !== "";
  const [filterOpen, setFilterOpen] = useState(narrowed);

  if (status.error)
    return <QueryError error={status.error} onRetry={() => void status.refetch()} />;
  if (!status.data)
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  const counts = status.data.counts;
  const everything = Object.values(counts).reduce((sum, count) => sum + count, 0);
  const picked = (data?.items ?? []).filter((item) => chosen.has(item.id));
  const stuck = picked.filter((item) => item.status === "problem" || item.status === "ignored");
  const acceptable = picked.filter((item) => item.can_accept);
  const droppable = picked.filter((item) => item.status === "problem" || item.status === "pending");
  const total = data?.total ?? 0;

  return (
    // 开关那一块占高: 窗口矮时整页滚动, 不把表格压到看不见
    <Stack gap="md" style={{ height: "100%", minHeight: narrow ? "60rem" : "38rem" }}>
      <RepackCard status={status.data} />
      <KeyHolds running={status.data.running} />
      <TabToolbar
        start={
          <>
            <HintedActionIcon
              size={36}
              variant={narrowed ? "filled" : "default"}
              label={t("files.filter")}
              onClick={() => setFilterOpen((open) => !open)}
            >
              <IconFilter size={16} />
            </HintedActionIcon>
            <EnumToggle
              options={VIEWS}
              value={view ?? "all"}
              onChange={(next) =>
                patch({
                  status: next === "all" ? undefined : next,
                  problem: undefined,
                  page: undefined,
                })
              }
              getLabel={(option) =>
                option === "all"
                  ? `${t("repack.all")} ${everything}`
                  : `${t(`repack.status.${option}`)} ${counts[option] ?? 0}`
              }
              ariaLabel={t("repack.statusLabel")}
            />
          </>
        }
        end={<ExportButton filter={filter} disabled={total === 0} />}
      />
      <BrowseFilterPanel opened={filterOpen}>
        <BrowseFilterSection label={t("repack.search")} icon={<IconSearch size={16} />}>
          <TextInput
            size="sm"
            aria-label={t("repack.search")}
            placeholder={t("repack.search")}
            value={text}
            onChange={(event) =>
              patch({ q: event.currentTarget.value || undefined, page: undefined })
            }
          />
        </BrowseFilterSection>
        <BrowseFilterSection
          label={t("repack.problemLabel")}
          icon={<IconAlertTriangle size={16} />}
        >
          <Select
            size="sm"
            w="max-content"
            aria-label={t("repack.problemLabel")}
            placeholder={t("repack.allProblems")}
            clearable
            data={CLOUD115_ORIGINAL_PROBLEMS.filter(
              (item) => item === problem || (status.data.problems[item] ?? 0) > 0,
            ).map((item) => ({
              value: item,
              label: `${t(`repack.problem.${item}`)} ${status.data.problems[item] ?? 0}`,
            }))}
            value={problem ?? null}
            onChange={(next) =>
              patch({
                problem: next ?? undefined,
                status: next === null ? view : "problem",
                page: undefined,
              })
            }
          />
        </BrowseFilterSection>
      </BrowseFilterPanel>
      {query.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {query.error && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {data && total === 0 && (
        <EmptyState
          variant={narrowed || view !== undefined ? "filtered" : "empty"}
          message={narrowed || view !== undefined ? undefined : t("repack.empty")}
          onClearFilters={() =>
            patch({ status: undefined, problem: undefined, q: undefined, page: undefined })
          }
        />
      )}
      {data && total > 0 && (
        <ListToolbar
          totalPages={Math.max(1, Math.ceil(total / PAGE_SIZE))}
          page={page}
          onChange={setPage}
          header={
            <SelectionBar count={picked.length} usableWhenEmpty={problem !== undefined}>
              <Button
                size="xs"
                variant="light"
                leftSection={<IconRefresh size={14} />}
                loading={actions.retry.isPending}
                disabled={stuck.length === 0}
                onClick={() => actions.retry.mutate({ body: { ids: idsOf(stuck) } })}
              >
                {t("repack.retry")}
              </Button>
              <Button
                size="xs"
                variant="light"
                leftSection={<IconCheck size={14} />}
                disabled={acceptable.length === 0 || actions.retry.isPending}
                onClick={() =>
                  actions.retry.mutate({
                    body: { ids: idsOf(acceptable), accept: true },
                  })
                }
              >
                {t("repack.accept")}
              </Button>
              <Button
                size="xs"
                variant="light"
                color={toneColor("neutral")}
                leftSection={<IconBan size={14} />}
                loading={actions.ignore.isPending}
                disabled={droppable.length === 0}
                onClick={() => actions.ignore.mutate({ body: { ids: idsOf(droppable) } })}
              >
                {t("repack.ignore")}
              </Button>
              {problem !== undefined && (
                <Button
                  size="xs"
                  variant="light"
                  disabled={actions.retry.isPending}
                  onClick={() => {
                    const seen = status.data.problems_seen?.[problem];
                    const title = t("repack.retryAll", {
                      count: status.data.problems[problem] ?? 0,
                    });
                    void confirm({
                      title,
                      message: t("repack.retryAllConfirm"),
                      confirmLabel: title,
                      danger: false,
                    }).then((ok) => {
                      if (ok) actions.retry.mutate({ body: { problem, seen } });
                    });
                  }}
                >
                  {t("repack.retryAll", { count: status.data.problems[problem] ?? 0 })}
                </Button>
              )}
            </SelectionBar>
          }
        >
          <Table.ScrollContainer minWidth={1080}>
            <Table verticalSpacing="xs">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th w={36}>
                    <Checkbox
                      size="xs"
                      aria-label={t("repack.selectPage")}
                      checked={picked.length === data.items.length}
                      indeterminate={picked.length > 0 && picked.length < data.items.length}
                      onChange={(event) =>
                        setSelection({
                          shown,
                          ids: new Set(event.currentTarget.checked ? idsOf(data.items) : []),
                        })
                      }
                    />
                  </Table.Th>
                  <SortableTh field="number" label={t("files.number")} {...sort} />
                  <SortableTh field="status" label={t("repack.statusLabel")} {...sort} />
                  <SortableTh field="folder" label={t("repack.folder")} {...sort} />
                  <SortableTh field="size" label={t("files.size")} {...sort} ta="right" />
                  <SortableTh field="video" label={t("repack.video")} {...sort} />
                  <SortableTh field="sha1" label="SHA-1" {...sort} />
                  <SortableTh field="key" label={t("repack.key")} {...sort} />
                  <SortableTh field="updated_at" label={t("repack.updated")} {...sort} />
                  <Table.Th />
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {data.items.map((item) => (
                  <OriginalRow
                    key={item.id}
                    item={item}
                    actions={actions}
                    chosen={chosen.has(item.id)}
                    onChoose={(on) => {
                      const next = new Set(chosen);
                      if (on) next.add(item.id);
                      else next.delete(item.id);
                      setSelection({ shown, ids: next });
                    }}
                    onOpen={() => setOpened(item)}
                    onNumber={() => setNumbering(item)}
                  />
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </ListToolbar>
      )}
      {opened !== null && (
        <OriginalDetails key={opened.id} item={opened} onClose={() => setOpened(null)} />
      )}
      {numbering !== null && (
        <OriginalNumberModal
          key={numbering.id}
          item={numbering}
          onClose={() => setNumbering(null)}
        />
      )}
    </Stack>
  );
}

function OriginalRow({
  item,
  actions,
  chosen,
  onChoose,
  onOpen,
  onNumber,
}: {
  item: Cloud115OriginalItem;
  actions: ReturnType<typeof useRepackActions>;
  chosen: boolean;
  onChoose: (on: boolean) => void;
  onOpen: () => void;
  onNumber: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const sha1 = item.pack_sha1 ?? item.old_sha1 ?? "";
  const stuck = item.status === "problem" || item.status === "ignored";
  const askUndo = () => {
    void confirm({
      title: t("repack.undo"),
      message: t("repack.undoConfirm"),
      confirmLabel: t("repack.undo"),
      danger: false,
    }).then((ok) => {
      if (ok) actions.undo.mutate({ path: { original_id: item.id } });
    });
  };
  const only = { ids: [item.id] };
  return (
    <Table.Tr>
      <Table.Td>
        <Checkbox
          size="xs"
          aria-label={t("repack.select", { name: item.number ?? item.path })}
          checked={chosen}
          onChange={(event) => onChoose(event.currentTarget.checked)}
        />
      </Table.Td>
      <Table.Td style={{ whiteSpace: "nowrap" }}>
        <Text size="sm" c={item.number == null ? "dimmed" : undefined}>
          {[item.number ?? t("repack.noNumber"), partLabel(item.cd)]
            .filter((part) => part !== "")
            .join(" ")}
        </Text>
        <Text size="xs" c="dimmed">
          {item.version}
        </Text>
      </Table.Td>
      <Table.Td>
        <Badge size="sm" variant="light" color={toneColor(TONE[item.status])} miw="max-content">
          {item.status === "working"
            ? t(`repack.step.${item.step}`)
            : t(`repack.status.${item.status}`)}
        </Badge>
        {item.status === "problem" && item.problem != null && (
          <Text size="xs" style={{ overflowWrap: "anywhere" }}>
            {t(`repack.problem.${item.problem}`)}
          </Text>
        )}
        {item.detail != null && (
          <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
            {item.detail}
          </Text>
        )}
      </Table.Td>
      <Table.Td>
        <Text size="xs" style={{ overflowWrap: "anywhere" }}>
          {item.folder}
        </Text>
      </Table.Td>
      <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
        {formatFileSize(item.size)}
      </Table.Td>
      <Table.Td>
        <Text size="xs">{videoFacts(item)}</Text>
        {item.duration_checked === false && (
          <Text size="xs" c="dimmed">
            {t(`repack.durationUnknown.${notCompared(item)}`)}
          </Text>
        )}
      </Table.Td>
      <Table.Td>
        {sha1 !== "" && (
          <Tooltip label={sha1}>
            <Text size="xs" ff="monospace" component="span">
              {sha1.slice(0, 8)}
            </Text>
          </Tooltip>
        )}
      </Table.Td>
      <Table.Td>
        <Text size="xs">{item.key_id ?? ""}</Text>
      </Table.Td>
      <Table.Td style={{ whiteSpace: "nowrap" }}>
        <Text size="xs">{formatTime(item.updated_at)}</Text>
      </Table.Td>
      <Table.Td>
        <Group gap={4} wrap="nowrap" justify="flex-end">
          <HintedActionIcon variant="subtle" label={t("batches.details")} onClick={onOpen}>
            <IconFileInfo size={16} />
          </HintedActionIcon>
          <Menu position="bottom-end">
            <Menu.Target>
              <HintedActionIcon
                variant="subtle"
                label={t("repack.more")}
                disabled={item.status === "working"}
              >
                <IconDots size={16} />
              </HintedActionIcon>
            </Menu.Target>
            <Menu.Dropdown>
              {item.problem != null && NUMBER_PROBLEMS.includes(item.problem) && (
                <Menu.Item leftSection={<IconHash size={14} />} onClick={onNumber}>
                  {t("repack.setNumber")}
                </Menu.Item>
              )}
              {stuck && (
                <Menu.Item
                  leftSection={<IconRefresh size={14} />}
                  onClick={() => actions.retry.mutate({ body: only })}
                >
                  {t("repack.retry")}
                </Menu.Item>
              )}
              {item.can_accept && (
                <Menu.Item
                  leftSection={<IconCheck size={14} />}
                  onClick={() => actions.retry.mutate({ body: { ...only, accept: true } })}
                >
                  {t(item.problem === "same_name" ? "repack.keepBoth" : "repack.accept")}
                </Menu.Item>
              )}
              {(item.status === "problem" || item.status === "pending") && (
                <Menu.Item
                  leftSection={<IconBan size={14} />}
                  onClick={() => actions.ignore.mutate({ body: only })}
                >
                  {t("repack.ignore")}
                </Menu.Item>
              )}
              {item.can_undo && (
                <Menu.Item leftSection={<IconArrowBackUp size={14} />} onClick={askUndo}>
                  {t("repack.undo")}
                </Menu.Item>
              )}
            </Menu.Dropdown>
          </Menu>
        </Group>
      </Table.Td>
    </Table.Tr>
  );
}

function ExportButton({
  filter,
  disabled,
}: {
  filter: { status?: Cloud115OriginalStatus; problem?: Cloud115OriginalProblem; text?: string };
  disabled: boolean;
}) {
  const { t } = useTranslation("cloud115");
  const download = useMutation({
    mutationFn: async () => {
      const { data } = await cloud115RepackOriginalsCsv({
        query: filter,
        parseAs: "blob",
        throwOnError: true,
      });
      if (!(data instanceof Blob)) return;
      const link = document.createElement("a");
      link.href = URL.createObjectURL(data);
      link.download = "cloud115-originals.csv";
      link.click();
      URL.revokeObjectURL(link.href);
    },
    onError: (error) =>
      notifications.show({
        color: notificationColor("error"),
        message: extractErrorMessage(error, t("repack.exportFailed")),
      }),
  });
  return (
    <Button
      size="sm"
      variant="default"
      leftSection={<IconTableExport size={16} />}
      loading={download.isPending}
      disabled={disabled}
      onClick={() => download.mutate()}
    >
      {t("repack.export")}
    </Button>
  );
}
