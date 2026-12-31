import {
  Badge,
  Box,
  Button,
  Checkbox,
  Collapse,
  Group,
  Paper,
  Progress,
  Stack,
  Text,
  UnstyledButton,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconChevronRight,
  IconAlertTriangle,
  IconLanguageOff,
  IconPlayerStop,
  IconPlugConnectedX,
  IconTrash,
} from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useUrlEnum, useUrlPage } from "@/lib/url-state";
import { useTranslation } from "react-i18next";
import { clearTaskGroupsScope, getTask, listTaskGroupTasks } from "@/client/sdk.gen";
import {
  batchSubmitTasksMutation,
  batchTasksMutation,
  clearTaskGroupMutation,
  clearTaskGroupsMutation,
  getTaskOverviewOptions,
  listTaskGroupsOptions,
  listTaskGroupTasksOptions,
} from "@/client/@tanstack/react-query.gen";
import type {
  ContentType,
  ScrapeSubmission,
  TaskBatchAction,
  TaskGroupClearResponse,
  TaskGroupCounts,
  TaskGroupItem,
  TaskGroupStatus,
} from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { TaskTree } from "@/components/task/task-tree";
import { GroupCancelDialog } from "@/components/task/group-cancel-dialog"; // (fork)
import { FilmCancelBar, useFilmSelection } from "@/components/task/group-film-selection"; // (fork)
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { invalidateTaskGroupQueries, invalidateTaskQueries } from "@/lib/connection";
import { useProgressStore } from "@/stores/progress";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FilterToggleButton } from "@/components/task/filter-toggle-button";
import { ListPagination } from "@/components/common/list-pagination";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { useLocalEnumPref } from "@/lib/ui-prefs";

const TASK_VIEWS = ["films", "all"] as const;
const GROUP_FILTERS = ["all", "active", "finished"] as const;

const GROUP_PAGE_SIZE = 20;
const TASK_PAGE_SIZE = 50;

type StatusFilter = "all" | TaskGroupStatus;

/** 秒数 → 「约 N 秒 / 分 / 时」; 单位来自 i18n. */
function useEtaText() {
  const { t } = useTranslation("tasks");
  return (seconds: number | null | undefined): string | null => {
    if (seconds == null) return null;
    if (seconds < 60) return t("groups.eta.seconds", { count: Math.max(1, seconds) });
    if (seconds < 3600) return t("groups.eta.minutes", { count: Math.round(seconds / 60) });
    return t("groups.eta.hours", {
      hours: Math.floor(seconds / 3600),
      minutes: Math.round((seconds % 3600) / 60),
    });
  };
}

/** 阶段计数 `已结束/总数`; 空阶段不显示. */
function PhaseBadge({ label, counts }: { label: string; counts: TaskGroupCounts | undefined }) {
  const c = counts ?? { queued: 0, running: 0, done: 0, failed: 0 };
  const ended = (c.done ?? 0) + (c.failed ?? 0) + (c.cancelled ?? 0); // (fork) 已取消也算结束
  const total = (c.queued ?? 0) + (c.running ?? 0) + ended;
  if (total === 0) return null;
  const finished = ended;
  return (
    <Badge size="sm" variant="light" color={(c.failed ?? 0) > 0 ? "orange" : "gray"}>
      {label} {finished}/{total}
    </Badge>
  );
}

/** 重试翻译时并行取失败任务详情的数量. */
const RETRANSLATE_FETCH_CONCURRENCY = 4;

export function GroupTasks({ group }: { group: TaskGroupItem }) {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  const progressByTask = useProgressStore((s) => s.byTask);
  const [page, setPage] = useState(1);
  const [view, setView] = useLocalEnumPref("tasks.group.view", TASK_VIEWS, "films");
  const [translationFailedOnly, setTranslationFailedOnly] = useState(false);
  const [rescueFailedOnly, setRescueFailedOnly] = useState(false);
  const [warningsOnly, setWarningsOnly] = useState(false); // (fork)
  const [opened, setOpened] = useState<Set<number>>(() => new Set());
  const [focusId, setFocusId] = useState<number | null>(null);
  const films = useFilmSelection(); // (fork) 逐部勾选取消
  /** (fork) 换筛选或视图: 回第一页并清空勾选, 否则看不见的行也会被「取消所选」取消. */
  const resetList = () => {
    setPage(1);
    films.setSelected(new Set());
  };
  const tasksQuery = useQuery(
    listTaskGroupTasksOptions({
      path: { group_id: group.id },
      query: {
        view,
        translation_failed: translationFailedOnly || undefined,
        rescue_failed: rescueFailedOnly || undefined,
        has_warnings: warningsOnly || undefined, // (fork)
        limit: TASK_PAGE_SIZE,
        offset: (page - 1) * TASK_PAGE_SIZE,
      },
    }),
  );
  const { data, isLoading } = tasksQuery;
  const batchMutation = useMutation({
    ...batchTasksMutation(),
    onSuccess: (res, vars) => {
      const action: TaskBatchAction = vars.body.action;
      const unreviewed = res.skipped_unreviewed ?? 0; // (fork, R-94)
      const base =
        action === "retry" && (res.skipped_permanent ?? 0) > 0
          ? t("batch.retrySkippedPermanent", {
              count: res.affected ?? 0,
              skipped: res.skipped_permanent,
            })
          : t(`batch.${action}`, { count: res.affected ?? 0 });
      notifications.show({
        message: [base, unreviewed > 0 ? t("batch.skippedUnreviewed", { count: unreviewed }) : null]
          .filter(Boolean)
          .join(t("batch.separator")),
        // (fork) 做完了用完成色, 只是排上队 (重试) 用已提交色.
        color: notificationColor(action === "retry" ? "submitted" : "success"),
      });
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const retranslateMutation = useMutation({
    ...batchSubmitTasksMutation(),
    onSuccess: (res) => {
      notifications.show({
        message: t("groups.retranslateQueued", { count: res.submitted }),
        color: "blue",
      });
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const [collecting, setCollecting] = useState(false);

  // (fork) 与列表视图一样, 删任务记录先确认.
  async function handleDeleteTask(taskId: number) {
    const ok = await confirm({
      title: t("confirm.deleteTitle"),
      message: t("confirm.deleteMessage"),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    batchMutation.mutate({ body: { action: "delete", task_ids: [taskId] } });
  }

  /** 重试本组里翻译失败的影片: 取出失败的刮削任务载荷, 确认件数后按原文件重新提交 (只复用缓存的站点快照, 失败的译文不在缓存里所以会重译). */
  async function retranslateFailed() {
    setCollecting(true);
    try {
      const failedIds: number[] = [];
      for (let offset = 0; ; offset += 200) {
        const { data: part } = await listTaskGroupTasks({
          path: { group_id: group.id },
          query: { view: "all", translation_failed: true, limit: 200, offset },
          throwOnError: true,
        });
        for (const item of part.items) {
          if (item.type === "scrape" && item.translation_failed) failedIds.push(item.id);
        }
        if (offset + 200 >= part.total) break;
      }
      // 有限并发取详情 (载荷里才有文件 id / 番号 / 条目), 按 media_id ?? number 去重后再弹确认框.
      const submissions = new Map<string, ScrapeSubmission>();
      const queue = [...failedIds];
      const worker = async () => {
        for (let id = queue.shift(); id !== undefined; id = queue.shift()) {
          const { data: task } = await getTask({ path: { task_id: id }, throwOnError: true });
          const payload = task.payload ?? {};
          const mediaId = typeof payload.media_file_id === "number" ? payload.media_file_id : null;
          const number = typeof payload.number === "string" ? payload.number : null;
          if (mediaId == null && number == null) continue;
          const key = mediaId != null ? `m${mediaId}` : `n${number}`;
          if (submissions.has(key)) continue;
          submissions.set(key, {
            type: "scrape",
            media_id: mediaId,
            number,
            content_type: (payload.content_type as ContentType | undefined) ?? null,
            use_cache: ["metadata", "trans"],
            legacy_nfo: payload.legacy_nfo === true,
            // 只补译, 不链自动整理 (整理只由用户本人发起); 沿用原任务指明的条目
            no_organize: true,
            variant: typeof payload.variant === "string" ? payload.variant : "",
          });
        }
      };
      await Promise.all(Array.from({ length: RETRANSLATE_FETCH_CONCURRENCY }, worker));
      if (submissions.size === 0) {
        notifications.show({ message: t("groups.retranslateNone"), color: "gray" });
        return;
      }
      const ok = await confirm({
        title: t("groups.retranslateTitle"),
        message: t("groups.retranslateMessage", { count: submissions.size }),
        confirmLabel: t("groups.retranslate"),
      });
      if (!ok) return;
      retranslateMutation.mutate({ body: { submissions: [...submissions.values()] } });
    } catch (err) {
      notifications.show({ message: extractErrorMessage(err, t("listLoadFailed")), color: "red" });
    } finally {
      setCollecting(false);
    }
  }
  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / TASK_PAGE_SIZE));

  return (
    <Stack gap="xs" pt="xs">
      <Group justify="space-between">
        <EnumToggle
          options={TASK_VIEWS}
          value={view}
          getLabel={(v) => (v === "all" ? t("groups.view.all") : t("groups.view.films"))}
          onChange={(v) => {
            setView(v);
            resetList();
          }}
        />
        {((group.translation_failed ?? 0) > 0 || translationFailedOnly) && (
          <FilterToggleButton
            active={translationFailedOnly}
            icon={<IconLanguageOff size={14} />}
            onToggle={() => {
              setTranslationFailedOnly(!translationFailedOnly);
              resetList();
            }}
          >
            {t("translationFailed.filter")}
          </FilterToggleButton>
        )}
        {((group.rescue_failed ?? 0) > 0 || rescueFailedOnly) && (
          <FilterToggleButton
            active={rescueFailedOnly}
            icon={<IconPlugConnectedX size={14} />}
            onToggle={() => {
              setRescueFailedOnly(!rescueFailedOnly);
              resetList();
            }}
          >
            {t("rescueFailed.filter")}
          </FilterToggleButton>
        )}
        {/* (fork) 分组没带问题计数, 开关常显 */}
        <FilterToggleButton
          active={warningsOnly}
          icon={<IconAlertTriangle size={14} />}
          onToggle={() => {
            setWarningsOnly(!warningsOnly);
            resetList();
          }}
        >
          {t("warnings.filter")}
        </FilterToggleButton>
        {(group.translation_failed ?? 0) > 0 && (
          <Button
            size="xs"
            variant="light"
            loading={collecting || retranslateMutation.isPending}
            onClick={() => void retranslateFailed()}
          >
            {t("groups.retranslate")}
          </Button>
        )}
        <Text size="xs" c="dimmed">
          {t("groups.taskTotal", { count: total })}
        </Text>
      </Group>
      <FilmCancelBar items={data?.items ?? []} films={films} />
      <TaskTree
        tasks={data?.items ?? []}
        selection={films.selection}
        progressByTask={progressByTask}
        opened={opened}
        focusId={focusId}
        onToggle={(id) => {
          const closing = opened.has(id);
          setOpened((prev) => {
            const next = new Set(prev);
            if (closing) next.delete(id);
            else next.add(id);
            return next;
          });
          setFocusId(closing ? null : id);
        }}
        actions={{
          onCancel: (taskId) =>
            batchMutation.mutate({ body: { action: "cancel", task_ids: [taskId] } }),
          onRetry: (taskId) =>
            batchMutation.mutate({ body: { action: "retry", task_ids: [taskId] } }),
          onDelete: (taskId) => void handleDeleteTask(taskId),
          pending: batchMutation.isPending,
        }}
      />
      {tasksQuery.isError && (
        <QueryError error={tasksQuery.error} onRetry={() => void tasksQuery.refetch()} />
      )}
      {!isLoading && !tasksQuery.isError && total === 0 && <EmptyState message={t("empty")} />}
      <ListPagination totalPages={pages} page={page} onChange={setPage} />
    </Stack>
  );
}

/** (fork) 清除结果的通知: 如实写清清了几个、归档几个、留下几个及原因 (批量与单条清除共用). */
function useClearNotice() {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  return {
    onSuccess: (res: TaskGroupClearResponse) => {
      notifications.show({
        message: [
          t("groups.clearDone", {
            deleted: res.deleted_tasks ?? 0,
            cleared: res.cleared ?? 0,
            skipped: res.skipped ?? 0,
          }),
          (res.archived ?? 0) > 0 ? t("groups.clearArchived", { count: res.archived }) : null,
          (res.skipped_pending_descendants ?? 0) + (res.skipped_failed_descendants ?? 0) > 0
            ? t("groups.clearSkipped", {
                status: res.skipped_status ?? 0,
                pending: res.skipped_pending_descendants ?? 0,
                failed: res.skipped_failed_descendants ?? 0,
              })
            : null,
          (res.skipped_retained ?? 0) > 0
            ? t("groups.clearRetained", { count: res.skipped_retained })
            : null,
          (res.skipped_translation_failed ?? 0) > 0
            ? t("groups.clearTranslationFailed", { count: res.skipped_translation_failed })
            : null,
        ]
          .filter(Boolean)
          .join("；"),
        color: notificationColor("success"),
      });
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    },
    onError: (err: unknown) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  };
}

function GroupRow({ group }: { group: TaskGroupItem }) {
  const { t } = useTranslation(["tasks", "common"]);
  const etaText = useEtaText();
  const [open, setOpen] = useState(false);
  const [cancelOpen, setCancelOpen] = useState(false); // (fork)
  const clearNotice = useClearNotice();
  const clearOne = useMutation({ ...clearTaskGroupMutation(), ...clearNotice });
  const finished = group.status === "finished";
  async function handleClearOne() {
    const ok = await confirm({
      title: t("groups.clearOneTitle"),
      message: t("groups.clearOneMessage"),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    clearOne.mutate({ path: { group_id: group.id }, query: { include_failed: true } });
  }
  const counts = group.counts;
  const source = typeof group.params?.source === "string" ? group.params.source : null;
  const taskType = typeof group.params?.task_type === "string" ? group.params.task_type : null;
  const kindLabel = t(`groups.kind.${group.kind}`);
  const typeLabel = taskType ? t(`submit.types.${taskType}`, { defaultValue: kindLabel }) : null;
  const heading = [
    typeLabel ?? (source ? t(`groups.source.${source}`, { defaultValue: kindLabel }) : kindLabel),
  ]
    .concat(group.title ? [group.title] : [])
    .join(" · ");
  const created = new Date(group.created_at).toLocaleString();
  const eta = etaText(group.eta_seconds);
  const pct = (n: number | undefined) => (group.total > 0 ? ((n ?? 0) / group.total) * 100 : 0);

  return (
    <Paper withBorder radius="md" p="sm">
      <Group gap="xs" wrap="nowrap" align="flex-start">
        <UnstyledButton
          onClick={() => setOpen((v) => !v)}
          style={{ display: "block", flex: 1, minWidth: 0 }}
          aria-expanded={open}
        >
          <Group gap="xs" wrap="nowrap" align="flex-start">
            <IconChevronRight
              size={16}
              style={{ transform: open ? "rotate(90deg)" : undefined, flexShrink: 0, marginTop: 3 }}
            />
            <Stack gap={6} style={{ flex: 1, minWidth: 0 }}>
              <Group justify="space-between" wrap="wrap" gap="xs">
                <Text fw={600} size="sm" truncate style={{ minWidth: 0 }}>
                  {heading}
                </Text>
                <Group gap="xs" wrap="wrap">
                  {(group.awaiting_review ?? 0) > 0 && (
                    <Badge size="sm" color={toneColor("warning")} variant="light">
                      {t("groups.awaitingReview", { count: group.awaiting_review })}
                    </Badge>
                  )}
                  {(group.translation_failed ?? 0) > 0 && (
                    <Badge size="sm" color={toneColor("warning")} variant="light">
                      {t("groups.translationFailed", { count: group.translation_failed })}
                    </Badge>
                  )}
                  {(group.rescue_failed ?? 0) > 0 && (
                    <Badge size="sm" color={toneColor("warning")} variant="light">
                      {t("groups.rescueFailed", { count: group.rescue_failed })}
                    </Badge>
                  )}
                  {group.organize_waiting && (
                    <Badge size="sm" color={toneColor("warning")} variant="light">
                      {t("groups.organizeWaiting")}
                    </Badge>
                  )}
                  <Badge
                    size="sm"
                    variant="light"
                    color={group.status === "active" ? toneColor("progress") : toneColor("neutral")}
                  >
                    {t(`groups.status.${group.status}`)}
                  </Badge>
                </Group>
              </Group>
              <Progress.Root size="sm">
                <Progress.Section value={pct(counts.done)} color={toneColor("success")} />
                <Progress.Section value={pct(counts.failed)} color={toneColor("danger")} />
                <Progress.Section value={pct(counts.cancelled)} color={toneColor("neutral")} />
                <Progress.Section
                  value={pct(counts.running)}
                  color={toneColor("progress")}
                  animated
                />
              </Progress.Root>
              <Group gap="md" wrap="wrap">
                <Text size="xs" fw={600}>
                  {group.percent}%
                </Text>
                <Text size="xs" c="dimmed">
                  {t("groups.counts", {
                    done: counts.done ?? 0,
                    failed: counts.failed ?? 0,
                    running: counts.running ?? 0,
                    queued: counts.queued ?? 0,
                    total: group.total,
                  })}
                </Text>
                {(counts.cancelled ?? 0) > 0 && (
                  <Text size="xs" c="dimmed">
                    {t("groups.cancelled", { count: counts.cancelled })}
                  </Text>
                )}
                {eta != null && (
                  <Text size="xs" c="dimmed">
                    {t("groups.eta.label", { value: eta })}
                  </Text>
                )}
                <Text size="xs" c="dimmed">
                  {created}
                </Text>
              </Group>
              <Group gap="xs" wrap="wrap">
                <PhaseBadge label={t("groups.phase.scrape")} counts={group.phases.scrape} />
                <PhaseBadge label={t("groups.phase.organize")} counts={group.phases.organize} />
                <PhaseBadge label={t("groups.phase.actor")} counts={group.phases.actor} />
                <PhaseBadge label={t("groups.phase.other")} counts={group.phases.other} />
              </Group>
            </Stack>
          </Group>
        </UnstyledButton>
        {!finished && (group.active_types?.length ?? 0) > 0 && (
          <HintedActionIcon
            variant="light"
            color="yellow"
            size="sm"
            label={t("groupCancel.open")}
            onClick={() => setCancelOpen(true)}
          >
            <IconPlayerStop size={14} />
          </HintedActionIcon>
        )}
        {finished && (
          <HintedActionIcon
            variant="light"
            color={toneColor("danger")}
            size="sm"
            label={t("groups.clearOne")}
            loading={clearOne.isPending}
            onClick={() => void handleClearOne()}
          >
            <IconTrash size={14} />
          </HintedActionIcon>
        )}
      </Group>
      <Collapse expanded={open}>{open && <GroupTasks group={group} />}</Collapse>
      <GroupCancelDialog group={group} opened={cancelOpen} onClose={() => setCancelOpen(false)} />
    </Paper>
  );
}

/** 任务页的分组视图: 顶部总览 + 一次请求一行的分组列表, 展开才看组内每部片. */
export function TaskGroupPanel() {
  const { t } = useTranslation(["tasks", "common"]);
  // (fork) 页码与状态筛选存进 URL (page / groupStatus), 后退或刷新后回到原位.
  const [page, setPage] = useUrlPage();
  const [filter, setFilter] = useUrlEnum<StatusFilter>("groupStatus", GROUP_FILTERS, "all");
  const [includeFailed, setIncludeFailed] = useState(false);

  const { data: overview } = useQuery(getTaskOverviewOptions());
  const { data, isLoading, isError, error, refetch } = useQuery(
    listTaskGroupsOptions({
      query: {
        status: filter === "all" ? undefined : [filter],
        limit: GROUP_PAGE_SIZE,
        offset: (page - 1) * GROUP_PAGE_SIZE,
      },
    }),
  );
  const clearMutation = useMutation({ ...clearTaskGroupsMutation(), ...useClearNotice() });

  async function handleClear() {
    // 点按钮时就有的请求: 之后新出现的不在这一批里.
    const listed = await clearTaskGroupsScope({ throwOnError: true }).catch(
      (err: unknown) =>
        void notifications.show({
          message: extractErrorMessage(err, t("common:toast.operationFailed")),
          color: "red",
        }),
    );
    if (!listed?.data) return;
    const ids = listed.data.group_ids;
    if (ids.length === 0) {
      notifications.show({ message: t("groups.clearNothing"), color: "blue" });
      return;
    }
    const ok = await confirm({
      title: t("groups.clearTitle"),
      // (fork) 勾了「含失败」后端连失败记录和日志一起删, 文案要跟着换.
      message: t(includeFailed ? "groups.clearMessageIncludeFailed" : "groups.clearMessage", {
        count: ids.length,
      }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    clearMutation.mutate({ body: { group_ids: ids, include_failed: includeFailed } });
  }

  const items = data?.items ?? [];
  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / GROUP_PAGE_SIZE));

  return (
    <Stack gap="sm" style={{ flex: 1, minHeight: 0, overflow: "auto" }}>
      <Group gap="md" wrap="wrap" style={{ flexShrink: 0 }}>
        <Badge size="lg" variant="light">
          {t("groups.overview.scrape", { count: overview?.scrape ?? 0 })}
        </Badge>
        <Badge
          size="lg"
          variant="light"
          color={overview?.worker_paused ? toneColor("warning") : toneColor("success")}
        >
          {t("groups.overview.organize", { count: overview?.organize ?? 0 })}
        </Badge>
        <Badge size="lg" variant="light" color="grape">
          {t("groups.overview.actor", { count: overview?.actor ?? 0 })}
        </Badge>
        <Text size="sm" c="dimmed">
          {t("groups.overview.groups", { count: overview?.active_groups ?? 0 })}
        </Text>
      </Group>
      <Group justify="space-between" wrap="wrap" style={{ flexShrink: 0 }}>
        <EnumToggle
          options={GROUP_FILTERS}
          value={filter}
          getLabel={(v) =>
            v === "all"
              ? t("filters.all")
              : v === "active"
                ? t("groups.status.active")
                : t("groups.status.finished")
          }
          onChange={(next) => {
            setFilter(next);
          }}
        />
        <Group gap="sm">
          <Checkbox
            size="xs"
            checked={includeFailed}
            onChange={(e) => setIncludeFailed(e.currentTarget.checked)}
            label={t("groups.clearIncludeFailed")}
          />
          <Button
            size="xs"
            variant="light"
            color={toneColor("danger")}
            leftSection={<IconTrash size={14} />}
            loading={clearMutation.isPending}
            onClick={() => void handleClear()}
          >
            {t("toolbar.clearDone")}
          </Button>
        </Group>
      </Group>
      <Box>
        <Stack gap="xs">
          {items.map((group) => (
            <GroupRow key={group.id} group={group} />
          ))}
        </Stack>
      </Box>
      {isError && (
        <Stack align="center" gap="xs" py="xl">
          <Text c={toneColor("danger")} size="sm">
            {t("listLoadFailed")}
          </Text>
          <Text c="dimmed" size="xs" ta="center">
            {extractErrorMessage(error, t("common:toast.operationFailed"))}
          </Text>
          <Button size="xs" variant="light" onClick={() => void refetch()}>
            {t("common:actions.retry")}
          </Button>
        </Stack>
      )}
      {!isLoading && !isError && items.length === 0 && <EmptyState message={t("empty")} />}
      <ListPagination totalPages={pages} page={page} onChange={setPage} />
    </Stack>
  );
}
