import {
  Badge,
  Box,
  Button,
  Code,
  Collapse,
  Drawer,
  Group,
  Menu,
  MultiSelect,
  Paper,
  ScrollArea,
  SimpleGrid,
  Stack,
  Text,
  Textarea,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconActivity,
  IconAlertTriangle,
  IconCategory,
  IconChevronDown,
  IconChevronUp,
  IconDots,
  IconFilter,
  IconLanguageOff,
  IconListDetails,
  IconPlayerPause,
  IconPlayerPlay,
  IconPlayerStop,
  IconPlugConnectedX,
  IconPlus,
  IconRefresh,
  IconTrash,
} from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { Liquid } from "liquidjs";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  batchTasksMutation,
  getTaskResumeQueryKey,
  getTaskWorkerOptions,
  getTaskWorkerQueryKey,
  listTasksOptions,
  pauseTaskWorkerMutation,
  resumeTaskWorkerMutation,
} from "@/client/@tanstack/react-query.gen";
import { batchSubmitTasks, batchTaskScope } from "@/client/sdk.gen";
import type { TaskBatchAction, TaskStatus, TaskType } from "@/client/types.gen";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListToolbar } from "@/components/common/list-toolbar";
import { PageSizeSelect } from "@/components/common/page-size-select";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import { BrowseFilterPanel, BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { PageHeader } from "@/components/common/page-header";
import { FilterToggleButton } from "@/components/task/filter-toggle-button";
import { Cloud115TasksSummary } from "@/components/cloud115/tasks-summary"; // (fork)
import { ConnectionTasksHint } from "@/components/connections/connection-alert"; // (fork)
import { HeldBanner } from "@/components/task/held-banner";
import { PausedBanner } from "@/components/task/paused-banner"; // (fork)
import { ResumeBanner } from "@/components/task/resume-banner";
import { TaskGroupPanel } from "@/components/task/task-group-panel";
import { SchedulesPage } from "@/components/schedule/schedules-page"; // (fork)
import { TaskSubmitModal } from "@/components/task/task-submit-modal";
import { TabToolbar } from "@/components/common/tab-toolbar"; // (fork)
import { TaskViewSwitch } from "@/components/task/task-view-switch"; // (fork)
import { TaskTree } from "@/components/task/task-tree";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { useResettingState } from "@/hooks/use-resetting-state";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { invalidateTaskQueries, invalidateTaskGroupQueries } from "@/lib/connection";
import { TASK_STATUSES, TASK_TYPES } from "@/lib/exhaustive-maps";
import { childCountOf } from "@/lib/task/display";
import { useProgressStore } from "@/stores/progress";
import { useUIStore } from "@/stores/ui";

/**
 * LiquidJS 批量刮削模板引擎, 用于将模板渲染为一组番号预览. 语法: https://liquidjs.com/
 * 例: {% for i in (1..50) %}\nMIDV-{{ i | plus: 100 }}\n{% endfor %}
 */
const engine = new Liquid();

/** 与 `POST /tasks/batch/submit` 的 `submissions` 上限一致; 超出后端直接 422. */
const MAX_BATCH_SUBMIT = 1000;

const tasksSearchSchema = z.object({
  status: z.array(z.enum(TASK_STATUSES)).optional(),
  type: z.array(z.enum(TASK_TYPES)).optional(),
  /** 只看含翻译失败 (影片仍是原文) 的刮削的链. */
  translationFailed: z.boolean().optional(),
  /** (fork) 只看记过未解决的兜底站失败的链. */
  rescueFailed: z.boolean().optional(),
  /** (fork) 只看含「完成但有问题」任务的链. */
  hasWarnings: z.boolean().optional(),
  page: z.coerce.number().int().min(1).catch(1).default(1),
  /** groups: 一次请求一行 (默认); tasks: 旧的全部任务树. */
  view: z.enum(["groups", "tasks"]).catch("groups").default("groups"),
  /** (fork) 分组视图的状态筛选 (默认「全部」不写进地址). */
  groupStatus: z.enum(["active", "finished"]).optional().catch(undefined),
  /** (fork) 定时任务并入任务页: `?tab=schedules` 显示原定时任务页, 缺省是任务列表. */
  tab: z.enum(["schedules"]).optional().catch(undefined),
});

export const Route = createFileRoute("/tasks")({
  validateSearch: tasksSearchSchema,
  search: { middlewares: [stripSearchParams({ page: 1, view: "groups" })] },
  component: TasksRoute,
});

/**
 * (fork) 任务页外壳: 三个分页 (按请求 / 全部任务 / 定时任务) 共用同一个页头 —
 * 页面级横幅、标题「任务」、页面级操作 (暂停 / 批量刮削 / 更多) 与分页切换位置固定, 切换分页不跳.
 * 分页自己的计数与操作在各分页内容区顶部的工具栏行 (见 docs/dev/ui-guidelines.md「带分页的页面」).
 */
function TasksRoute() {
  // 本次改动禁止新增 i18n key: 窄屏图标按钮的说明复用 feeds 命名空间的通用标签.
  const { t } = useTranslation(["tasks", "common", "feeds"]);
  const { tab, view } = Route.useSearch();
  const queryClient = useQueryClient();
  const [submitOpen, setSubmitOpen] = useState(false);
  const [batchOpen, setBatchOpen] = useState(false);
  const [template, setTemplate] = useState("");
  const [preview, setPreview] = useState<string[]>([]);
  const [previewError, setPreviewError] = useState<string | null>(null); // (fork)
  const [batchSubmitting, setBatchSubmitting] = useState(false);
  const narrow = useNarrowViewport();
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const schedules = tab === "schedules";

  const { data: worker } = useQuery(getTaskWorkerOptions());
  const paused = worker?.paused === true;

  // (fork) 暂停 / 继续失败要说出来.
  const onWorkerError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });
  const pauseMutation = useMutation({
    ...pauseTaskWorkerMutation(),
    onError: onWorkerError,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: getTaskWorkerQueryKey() });
      invalidateTaskGroupQueries(queryClient);
    },
  });
  const resumeMutation = useMutation({
    ...resumeTaskWorkerMutation(),
    onError: onWorkerError,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: getTaskWorkerQueryKey() });
      // 普通恢复等同「继续」, 启动时的待决定状态随之清掉.
      void queryClient.invalidateQueries({ queryKey: getTaskResumeQueryKey() });
      invalidateTaskGroupQueries(queryClient);
    },
  });

  useEffect(() => {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      if (!template.trim()) {
        setPreview([]);
        setPreviewError(null);
        return;
      }
      engine
        .parseAndRender(template)
        .then((result: string) => {
          const lines = result
            .split("\n")
            .map((l: string) => l.trim())
            .filter((l: string) => l.length > 0);
          // 同番号去重: 后端按 casefold 判重, 这里先对齐, 免得提交数少于预览数.
          setPreview([...new Map(lines.map((line) => [line.toUpperCase(), line])).values()]);
          setPreviewError(null);
        })
        .catch((err: unknown) => {
          setPreview([]);
          setPreviewError(err instanceof Error ? err.message : String(err)); // (fork) 写错了要说哪里错
        });
    }, 300);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [template]);

  async function handleBatchSubmit() {
    setBatchSubmitting(true);
    try {
      const { data: result } = await batchSubmitTasks({
        body: { submissions: preview.map((number) => ({ type: "scrape", number })) },
        throwOnError: true,
      });
      if (result.submitted > 0) {
        notifications.show({
          message: t("common:toast.batchScrapeStarted", { count: result.submitted }),
          color: "blue",
        });
      }
      if (result.missing + result.skipped > 0) {
        notifications.show({
          message: t("common:toast.batchScrapeFailed", { count: result.missing + result.skipped }),
          color: "red",
        });
      }
      setTemplate("");
      setPreview([]);
      setBatchOpen(false);
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.batchScrapeFailed")),
        color: "red",
      });
    } finally {
      setBatchSubmitting(false);
    }
  }

  const renderBatchPanel = (framed: boolean) => (
    <BatchScrapePanel
      template={template}
      onTemplateChange={setTemplate}
      preview={preview}
      previewError={previewError}
      submitting={batchSubmitting}
      onSubmit={() => void handleBatchSubmit()}
      framed={framed}
    />
  );
  const togglePause = () => (paused ? resumeMutation.mutate({}) : pauseMutation.mutate({}));
  const pauseBusy = pauseMutation.isPending || resumeMutation.isPending;

  return (
    <Stack
      gap="md"
      // 定时任务分页是普通文档流; 另两个分页钉高, 表体在内部滚动.
      style={schedules ? undefined : { height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" }}
    >
      <ResumeBanner />
      <HeldBanner />
      <PausedBanner /> {/* (fork) */}
      <ConnectionTasksHint />
      <Cloud115TasksSummary /> {/* (fork) */}
      {narrow ? (
        // 窄屏: 标题行只留页面级的图标按钮; 分页自己的筛选与批量操作在分页内容区的工具栏行.
        <Group justify="space-between" wrap="wrap" gap="xs" style={{ flexShrink: 0 }}>
          <Title order={2}>{t("title")}</Title>
          <Group gap={4} wrap="nowrap" ml="auto" style={{ flexShrink: 0 }}>
            <HintedActionIcon
              label={paused ? t("worker.resume") : t("worker.pause")}
              variant={paused ? "filled" : "light"}
              size="lg"
              loading={pauseBusy}
              onClick={togglePause}
            >
              {paused ? <IconPlayerPlay size={16} /> : <IconPlayerPause size={16} />}
            </HintedActionIcon>
            <Menu position="bottom-end" width={220} shadow="md">
              <Menu.Target>
                <HintedActionIcon variant="light" size="lg" label={t("feeds:columns.actions")}>
                  <IconDots size={16} />
                </HintedActionIcon>
              </Menu.Target>
              <Menu.Dropdown>
                <Menu.Item
                  leftSection={<IconListDetails size={14} />}
                  onClick={() => setBatchOpen(true)}
                >
                  {t("batchScrape.toggle")}
                </Menu.Item>
                {/* (fork) 手选任务类型的通用提交表单收进菜单 (原为页头主按钮). */}
                <Menu.Item leftSection={<IconPlus size={14} />} onClick={() => setSubmitOpen(true)}>
                  {t("common:actions.submit")}
                </Menu.Item>
              </Menu.Dropdown>
            </Menu>
          </Group>
        </Group>
      ) : (
        <>
          <div style={{ flexShrink: 0 }}>
            <PageHeader
              title={t("title")}
              actions={
                <>
                  <Button
                    size="sm"
                    variant={paused ? "filled" : "default"}
                    leftSection={
                      paused ? <IconPlayerPlay size={16} /> : <IconPlayerPause size={16} />
                    }
                    loading={pauseBusy}
                    onClick={togglePause}
                  >
                    {paused ? t("worker.resume") : t("worker.pause")}
                  </Button>
                  <Button
                    size="sm"
                    variant={batchOpen ? "filled" : "default"}
                    leftSection={<IconListDetails size={16} />}
                    onClick={() => setBatchOpen((v) => !v)}
                  >
                    {t("batchScrape.toggle")}
                  </Button>
                  {/* (fork) 手选任务类型的通用提交表单收进「更多」(原为页头主按钮). */}
                  <Menu position="bottom-end" width={240} shadow="md">
                    <Menu.Target>
                      <Button
                        size="sm"
                        variant="default"
                        rightSection={<IconChevronDown size={14} />}
                      >
                        {t("toolbar.more")}
                      </Button>
                    </Menu.Target>
                    <Menu.Dropdown>
                      <Menu.Item
                        leftSection={<IconPlus size={14} />}
                        onClick={() => setSubmitOpen(true)}
                      >
                        {t("actions.submit")}
                      </Menu.Item>
                    </Menu.Dropdown>
                  </Menu>
                </>
              }
            />
          </div>

          <Box style={{ flexShrink: 0 }}>
            <Collapse expanded={batchOpen}>{renderBatchPanel(true)}</Collapse>
          </Box>
        </>
      )}
      <div style={{ flexShrink: 0 }}>
        <TaskViewSwitch current={schedules ? "schedules" : view} />
      </div>
      {schedules ? <SchedulesPage /> : <TasksPage />}
      {narrow ? (
        <Drawer
          opened={batchOpen}
          onClose={() => setBatchOpen(false)}
          title={t("batchScrape.toggle")}
          position="bottom"
          size="65%"
        >
          {renderBatchPanel(false)}
        </Drawer>
      ) : null}
      <TaskSubmitModal opened={submitOpen} onClose={() => setSubmitOpen(false)} />
    </Stack>
  );
}
const CANCELABLE_STATUSES: TaskStatus[] = ["queued", "running"];
const FAILED_STATUS: TaskStatus[] = ["failed"];
const DONE_STATUS: TaskStatus[] = ["done"];

function intersectStatuses(
  current: TaskStatus[] | undefined,
  allowed: TaskStatus[],
): TaskStatus[] | null {
  if (current == null || current.length === 0) {
    return allowed;
  }
  const next = current.filter((status) => allowed.includes(status));
  return next.length === 0 ? null : next;
}

function filterBatchBody(
  search: {
    status?: TaskStatus[];
    type?: TaskType[];
    translationFailed?: boolean;
    rescueFailed?: boolean;
    hasWarnings?: boolean;
  },
  allowed: TaskStatus[],
): { status: TaskStatus[]; type?: TaskType[] } | null {
  // 批量接口不认「翻译失败」「兜底站失败」条件: 带着它们按状态 / 类型批量操作会波及列表里没显示的任务.
  if (
    search.translationFailed === true ||
    search.rescueFailed === true ||
    search.hasWarnings === true
  ) {
    return null;
  }
  const status = intersectStatuses(search.status, allowed);
  if (status == null) {
    return null;
  }
  return search.type != null && search.type.length > 0 ? { status, type: search.type } : { status };
}

/** 状态筛选按钮: 宽屏在页内成行, 窄屏移入筛选抽屉. */
function StatusFilterChips({
  selected,
  onToggle,
}: {
  selected: readonly TaskStatus[];
  onToggle: (status: TaskStatus) => void;
}) {
  const { t } = useTranslation("tasks");
  return (
    <>
      {TASK_STATUSES.map((status) => (
        <Button
          key={status}
          size="xs"
          variant={selected.includes(status) ? "filled" : "light"}
          onClick={() => onToggle(status)}
        >
          {t(`status.${status}`)}
        </Button>
      ))}
    </>
  );
}

/** 类型筛选: 一个可搜索的多选框 (类型有三十多种, 摊成按钮会占满半屏, 与「按请求」视图的单行筛选不一致). */
function TypeFilterSelect({
  selected,
  onChange,
}: {
  selected: readonly TaskType[];
  onChange: (types: TaskType[]) => void;
}) {
  const { t } = useTranslation("tasks");
  return (
    <MultiSelect
      size="xs"
      w={260}
      searchable
      clearable
      aria-label={t("submit.typeLabel")}
      placeholder={selected.length ? undefined : t("submit.typeLabel")}
      data={TASK_TYPES.map((type) => ({ value: type, label: t(`filters.${type}`) }))}
      value={[...selected]}
      onChange={(values) =>
        onChange(values.flatMap((v) => TASK_TYPES.filter((type) => type === v)))
      }
    />
  );
}

interface BatchScrapePanelProps {
  template: string;
  onTemplateChange: (value: string) => void;
  preview: readonly string[];
  previewError: string | null;
  submitting: boolean;
  onSubmit: () => void;
  /** 宽屏为页内带边框面板; 窄屏置于抽屉内, 外框由抽屉提供. */
  framed: boolean;
}

/** 批量刮削表单: 宽屏在钉高容器内 Collapse 展开, 窄屏置于 Drawer. */
function BatchScrapePanel({
  template,
  onTemplateChange,
  preview,
  previewError,
  submitting,
  onSubmit,
  framed,
}: BatchScrapePanelProps) {
  const { t } = useTranslation(["tasks", "common"]);
  const overLimit = preview.length > MAX_BATCH_SUBMIT;
  return (
    <Paper withBorder={framed} radius="md" p={framed ? "md" : undefined}>
      <SimpleGrid cols={{ base: 1, md: 2 }} spacing="md">
        <Stack gap="xs">
          <Text size="sm" fw={600}>
            {t("batchScrape.templateLabel")}
          </Text>
          <Text size="xs" c="dimmed">
            {t("batchScrape.templateDescription")}
          </Text>
          <Textarea
            value={template}
            onChange={(e) => onTemplateChange(e.currentTarget.value)}
            placeholder={"{% for i in (1..50) %}\nMIDV-{{ i | plus: 100 }}\n{% endfor %}"}
            autosize
            minRows={8}
            maxRows={8}
            ff="monospace"
          />
        </Stack>
        <Stack gap="xs">
          <Group gap="xs">
            <Text size="sm" fw={600}>
              {t("batchScrape.previewLabel")}
            </Text>
            {preview.length > 0 && (
              <Badge size="sm" variant="light">
                {preview.length}
              </Badge>
            )}
          </Group>
          <ScrollArea.Autosize
            mah={220}
            type="auto"
            style={{
              border: "1px solid var(--mantine-color-default-border)",
              borderRadius: "var(--mantine-radius-sm)",
            }}
          >
            {preview.length > 0 ? (
              <Code block style={{ border: "none" }}>
                {preview.join("\n")}
              </Code>
            ) : previewError !== null ? (
              <Text size="sm" c={toneColor("danger")} p="sm">
                {t("batchScrape.previewFailed", { reason: previewError })}
              </Text>
            ) : (
              <Text size="sm" c="dimmed" p="sm">
                {t("batchScrape.previewEmpty")}
              </Text>
            )}
          </ScrollArea.Autosize>
        </Stack>
      </SimpleGrid>
      <Group justify="space-between" align="center" mt="md">
        {overLimit ? (
          <Text size="xs" c="red">
            {t("common:validation.maxItems", { limit: MAX_BATCH_SUBMIT })}
          </Text>
        ) : (
          <span />
        )}
        <Button
          onClick={onSubmit}
          loading={submitting}
          disabled={preview.length === 0 || overLimit}
        >
          {t("batchScrape.submit", { count: preview.length })}
        </Button>
      </Group>
    </Paper>
  );
}

function TasksPage() {
  const { t } = useTranslation(["tasks", "common", "feeds"]);
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const queryClient = useQueryClient();
  const progressByTask = useProgressStore((s) => s.byTask);
  const limit = useUIStore((s) => s.pageSizes.tasks);

  const statusKey = (search.status ?? []).join(",");
  const typeKey = (search.type ?? []).join(",");
  const listKey = `${search.page}:${statusKey}:${typeKey}:${search.translationFailed === true}:${search.rescueFailed === true}:${search.hasWarnings === true}`;
  const [opened, setOpened] = useResettingState(() => new Set<number>(), listKey);
  const [focusId, setFocusId] = useResettingState<number | null>(() => null, listKey);
  const [filterOpen, setFilterOpen] = useState(false);
  const narrow = useNarrowViewport();
  const view = search.view;

  const offset = (search.page - 1) * limit;
  const { data, isLoading, isError, error, refetch } = useQuery(
    listTasksOptions({
      query: {
        status: search.status,
        type: search.type,
        translation_failed: search.translationFailed === true ? true : undefined,
        rescue_failed: search.rescueFailed === true ? true : undefined,
        has_warnings: search.hasWarnings === true ? true : undefined,
        offset,
        limit,
        sort_by: "created_at",
        order: "desc",
      },
    }),
  );

  const invalidate = () => {
    invalidateTaskQueries(queryClient);
    invalidateTaskGroupQueries(queryClient);
  };

  const batchMutation = useMutation({
    ...batchTasksMutation(),
    onSuccess: (res, vars) => {
      const action: TaskBatchAction = vars.body.action;
      const blockedPending = res.skipped_pending_descendants ?? 0;
      const blockedFailed = res.skipped_failed_descendants ?? 0;
      const blockedOther = res.skipped_other_descendants ?? 0;
      const retained = res.skipped_retained ?? 0;
      const translationKept = res.skipped_translation_failed ?? 0;
      const unreviewed = res.skipped_unreviewed ?? 0; // (fork, R-94)
      const base =
        action === "delete" && blockedPending > 0
          ? t("batch.deleteSkipped", { count: res.affected ?? 0, skipped: blockedPending })
          : action === "delete" && blockedFailed > 0
            ? t("batch.deleteSkippedFailed", { count: res.affected ?? 0, skipped: blockedFailed })
            : action === "delete" && blockedOther > 0
              ? t("batch.deleteSkippedOther", { count: res.affected ?? 0, skipped: blockedOther })
              : action === "retry" && (res.skipped_permanent ?? 0) > 0
                ? t("batch.retrySkippedPermanent", {
                    count: res.affected ?? 0,
                    skipped: res.skipped_permanent,
                  })
                : t(`batch.${action}`, { count: res.affected ?? 0 });
      notifications.show({
        message: [
          base,
          unreviewed > 0 ? t("batch.skippedUnreviewed", { count: unreviewed }) : null,
          retained > 0 ? t("groups.clearRetained", { count: retained }) : null,
          translationKept > 0
            ? t("groups.clearTranslationFailed", { count: translationKept })
            : null,
        ]
          .filter(Boolean)
          .join(t("batch.separator")),
        // (fork) 做完了用完成色, 只是排上队 (重试) 用已提交色.
        color: notificationColor(action === "retry" ? "submitted" : "success"),
      });
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const cancelFilter = filterBatchBody(search, CANCELABLE_STATUSES);
  const retryFilter = filterBatchBody(search, FAILED_STATUS);
  const deleteDoneFilter = filterBatchBody(search, DONE_STATUS);
  const deleteFailedFilter = filterBatchBody(search, FAILED_STATUS);

  async function handleDeleteTask(taskId: number) {
    const ok = await confirm({
      title: t("confirm.deleteTitle"),
      message: t("confirm.deleteMessage"),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    batchMutation.mutate({ body: { action: "delete", task_ids: [taskId] } });
  }

  async function handleFilterBatch(
    action: TaskBatchAction,
    body: { status: TaskStatus[]; type?: TaskType[] },
    title: string,
    message: (count: number) => string,
    confirmLabel: string,
  ) {
    // 点按钮时符合条件的任务: 之后新进的不在这一批里.
    const listed = await batchTaskScope({ query: { action, ...body }, throwOnError: true }).catch(
      (err: unknown) =>
        void notifications.show({
          message: extractErrorMessage(err, t("common:toast.operationFailed")),
          color: "red",
        }),
    );
    if (!listed?.data) return;
    const ids = listed.data.ids;
    if (ids.length === 0) {
      notifications.show({ message: t("batch.nothing"), color: "blue" });
      return;
    }
    const ok = await confirm({ title, message: message(ids.length), confirmLabel });
    if (!ok) return;
    batchMutation.mutate({ body: { action, ...body, seen_ids: ids } });
  }

  function toggleStatus(status: TaskStatus) {
    const current = search.status ?? [];
    const next = current.includes(status)
      ? current.filter((s) => s !== status)
      : [...current, status];
    void navigate({
      search: (prev) => ({ ...prev, status: next.length ? next : undefined, page: 1 }),
    });
  }

  function setTypes(next: TaskType[]) {
    void navigate({
      search: (prev) => ({ ...prev, type: next.length ? next : undefined, page: 1 }),
    });
  }

  function toggleTranslationFailed() {
    void navigate({
      search: (prev) => ({
        ...prev,
        translationFailed: prev.translationFailed === true ? undefined : true,
        page: 1,
      }),
    });
  }

  function toggleRescueFailed() {
    void navigate({
      search: (prev) => ({
        ...prev,
        rescueFailed: prev.rescueFailed === true ? undefined : true,
        page: 1,
      }),
    });
  }

  function toggleHasWarnings() {
    void navigate({
      search: (prev) => ({
        ...prev,
        hasWarnings: prev.hasWarnings === true ? undefined : true,
        page: 1,
      }),
    });
  }

  function handleExpandAll(ids: readonly number[]) {
    setFocusId(null);
    setOpened(new Set(ids));
  }

  function handleCollapseAll() {
    setFocusId(null);
    setOpened(new Set());
  }

  function runCancelFilter() {
    if (cancelFilter == null) return;
    void handleFilterBatch(
      "cancel",
      cancelFilter,
      t("confirm.cancelTitle"),
      (count) => t("confirm.cancelFilterMessage", { count }),
      t("actions.cancelTask"),
    );
  }

  function runRetryFilter() {
    if (retryFilter == null) return;
    void handleFilterBatch(
      "retry",
      retryFilter,
      t("confirm.retryFilterTitle"),
      (count) => t("confirm.retryFilterMessage", { count }),
      t("common:actions.retry"),
    );
  }

  function runClearDoneFilter() {
    if (deleteDoneFilter == null) return;
    void handleFilterBatch(
      "delete",
      deleteDoneFilter,
      t("confirm.clearDoneTitle"),
      (count) => t("confirm.clearDoneMessage", { count }),
      t("common:actions.delete"),
    );
  }

  function runClearFailedFilter() {
    if (deleteFailedFilter == null) return;
    void handleFilterBatch(
      "delete",
      deleteFailedFilter,
      t("confirm.clearFailedTitle"),
      (count) => t("confirm.clearFailedMessage", { count }),
      t("common:actions.delete"),
    );
  }

  const items = data?.items ?? [];
  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / limit));
  const expandableIds = items.filter((task) => childCountOf(task) > 0).map((task) => task.id);
  const canExpand = expandableIds.some((id) => !opened.has(id));
  const hasBatchActions =
    cancelFilter != null ||
    retryFilter != null ||
    deleteDoneFilter != null ||
    deleteFailedFilter != null;
  const hasActiveFilter =
    (search.status?.length ?? 0) > 0 ||
    (search.type?.length ?? 0) > 0 ||
    search.translationFailed === true ||
    search.rescueFailed === true ||
    search.hasWarnings === true;
  // (fork) 筛选面板开合持久化 (同片库 / 演员页); 没记录过时有生效条件就展开.
  const storedFilterOpen = useUIStore((st) => st.browseFilterOpen.tasks);
  const setBrowseFilterOpen = useUIStore((st) => st.setBrowseFilterOpen);
  const filterPanelOpen = storedFilterOpen ?? hasActiveFilter;

  const statusChips = (
    <>
      <StatusFilterChips selected={search.status ?? []} onToggle={toggleStatus} />
      <FilterToggleButton
        active={search.translationFailed === true}
        icon={<IconLanguageOff size={14} />}
        onToggle={toggleTranslationFailed}
      >
        {t("translationFailed.filter")}
      </FilterToggleButton>
      {search.translationFailed === true ? (
        <Text size="xs" c="dimmed" w="100%">
          {t("translationFailed.filterHint")}
        </Text>
      ) : null}
      <FilterToggleButton
        active={search.rescueFailed === true}
        icon={<IconPlugConnectedX size={14} />}
        onToggle={toggleRescueFailed}
      >
        {t("rescueFailed.filter")}
      </FilterToggleButton>
      <FilterToggleButton
        active={search.hasWarnings === true}
        icon={<IconAlertTriangle size={14} />}
        onToggle={toggleHasWarnings}
      >
        {t("warnings.filter")}
      </FilterToggleButton>
      {search.rescueFailed === true ? (
        <Text size="xs" c="dimmed" w="100%">
          {t("rescueFailed.filterHint")}
        </Text>
      ) : null}
    </>
  );
  const typeFilter = <TypeFilterSelect selected={search.type ?? []} onChange={setTypes} />;

  const batchActionButtons = (
    <Group gap="xs">
      {cancelFilter != null && (
        <Button
          size="xs"
          variant="light"
          color="yellow"
          leftSection={<IconPlayerStop size={14} />}
          loading={batchMutation.isPending}
          onClick={runCancelFilter}
        >
          {t("toolbar.cancel")}
        </Button>
      )}
      {retryFilter != null && (
        <Button
          size="xs"
          variant="light"
          leftSection={<IconRefresh size={14} />}
          loading={batchMutation.isPending}
          onClick={runRetryFilter}
        >
          {t("toolbar.retryFailed")}
        </Button>
      )}
      {deleteDoneFilter != null && (
        <Button
          size="xs"
          variant="light"
          color="red"
          leftSection={<IconTrash size={14} />}
          loading={batchMutation.isPending}
          onClick={runClearDoneFilter}
        >
          {t("toolbar.clearDone")}
        </Button>
      )}
      {deleteFailedFilter != null && (
        <Button
          size="xs"
          variant="light"
          color="red"
          leftSection={<IconTrash size={14} />}
          loading={batchMutation.isPending}
          onClick={runClearFailedFilter}
        >
          {t("toolbar.clearFailed")}
        </Button>
      )}
    </Group>
  );

  const treeActionButtons = (
    <Group gap="xs">
      <Button
        size="xs"
        variant="light"
        leftSection={<IconChevronDown size={14} />}
        disabled={!canExpand}
        onClick={() => handleExpandAll(expandableIds)}
      >
        {t("toolbar.expandAll")}
      </Button>
      <Button
        size="xs"
        variant="light"
        leftSection={<IconChevronUp size={14} />}
        disabled={opened.size === 0}
        onClick={handleCollapseAll}
      >
        {t("toolbar.collapseAll")}
      </Button>
    </Group>
  );

  // (fork) 分页自己的工具栏行 (计数 / 筛选 / 每页条数 / 窄屏菜单): 页头由外层 TasksRoute 统一渲染.
  const countText = (
    <Text size="sm" c="dimmed" truncate style={{ minWidth: 0 }}>
      {t("total", { count: total })}
    </Text>
  );

  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      {view === "tasks" &&
        (narrow ? (
          <TabToolbar
            start={countText}
            end={
              <>
                <HintedActionIcon
                  label={t("feeds:filter.title")}
                  variant={hasActiveFilter ? "filled" : "light"}
                  size="lg"
                  onClick={() => setFilterOpen(true)}
                >
                  <IconFilter size={16} />
                </HintedActionIcon>
                <Menu position="bottom-end" width={220} shadow="md">
                  <Menu.Target>
                    <HintedActionIcon variant="light" size="lg" label={t("feeds:columns.actions")}>
                      <IconDots size={16} />
                    </HintedActionIcon>
                  </Menu.Target>
                  <Menu.Dropdown>
                    <Menu.Item
                      leftSection={<IconChevronDown size={14} />}
                      disabled={!canExpand}
                      onClick={() => handleExpandAll(expandableIds)}
                    >
                      {t("toolbar.expandAll")}
                    </Menu.Item>
                    <Menu.Item
                      leftSection={<IconChevronUp size={14} />}
                      disabled={opened.size === 0}
                      onClick={handleCollapseAll}
                    >
                      {t("toolbar.collapseAll")}
                    </Menu.Item>
                    {hasBatchActions && <Menu.Divider />}
                    {cancelFilter != null && (
                      <Menu.Item
                        color="yellow"
                        leftSection={<IconPlayerStop size={14} />}
                        disabled={batchMutation.isPending}
                        onClick={runCancelFilter}
                      >
                        {t("toolbar.cancel")}
                      </Menu.Item>
                    )}
                    {retryFilter != null && (
                      <Menu.Item
                        leftSection={<IconRefresh size={14} />}
                        disabled={batchMutation.isPending}
                        onClick={runRetryFilter}
                      >
                        {t("toolbar.retryFailed")}
                      </Menu.Item>
                    )}
                    {deleteDoneFilter != null && (
                      <Menu.Item
                        color="red"
                        leftSection={<IconTrash size={14} />}
                        disabled={batchMutation.isPending}
                        onClick={runClearDoneFilter}
                      >
                        {t("toolbar.clearDone")}
                      </Menu.Item>
                    )}
                    {deleteFailedFilter != null && (
                      <Menu.Item
                        color="red"
                        leftSection={<IconTrash size={14} />}
                        disabled={batchMutation.isPending}
                        onClick={runClearFailedFilter}
                      >
                        {t("toolbar.clearFailed")}
                      </Menu.Item>
                    )}
                  </Menu.Dropdown>
                </Menu>
              </>
            }
          />
        ) : (
          // (fork) 与浏览页同款: 「筛选」开关 + 折叠面板 (状态 / 类型), 没有生效条件时默认收起; 每页条数在右.
          <Stack gap={0} style={{ flexShrink: 0 }}>
            <TabToolbar
              start={
                <>
                  <HintedActionIcon
                    label={t("feeds:filter.title")}
                    variant={hasActiveFilter ? "filled" : "default"}
                    size={36}
                    aria-expanded={filterPanelOpen}
                    onClick={() => setBrowseFilterOpen("tasks", !filterPanelOpen)}
                  >
                    <IconFilter size={18} />
                  </HintedActionIcon>
                  {countText}
                </>
              }
              end={
                <PageSizeSelect
                  sizeKey="tasks"
                  onChanged={() => void navigate({ search: (prev) => ({ ...prev, page: 1 }) })}
                />
              }
            />
            <BrowseFilterPanel opened={filterPanelOpen}>
              <BrowseFilterSection label={t("detail.status")} icon={<IconActivity size={16} />}>
                <Group gap="xs" wrap="wrap">
                  {statusChips}
                </Group>
              </BrowseFilterSection>
              <BrowseFilterSection label={t("submit.typeLabel")} icon={<IconCategory size={16} />}>
                {typeFilter}
              </BrowseFilterSection>
            </BrowseFilterPanel>
          </Stack>
        ))}

      {view === "groups" ? (
        <TaskGroupPanel />
      ) : (
        <ListToolbar
          totalPages={totalPages}
          page={search.page}
          onChange={(page, options) =>
            void navigate({ search: (prev) => ({ ...prev, page }), ...options })
          }
          trailing={narrow ? undefined : treeActionButtons}
          header={narrow || !hasBatchActions ? undefined : batchActionButtons}
        >
          <TaskTree
            tasks={items}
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

          {isError && (
            <Stack align="center" gap="xs" py="xl">
              <Text c="red" size="sm">
                {t("listLoadFailed")}
              </Text>
              <Text
                c="dimmed"
                size="xs"
                ta="center"
                style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}
              >
                {extractErrorMessage(error, t("common:toast.operationFailed"))}
              </Text>
              <Button size="xs" variant="light" onClick={() => void refetch()}>
                {t("common:actions.retry")}
              </Button>
            </Stack>
          )}

          {!isLoading && !isError && items.length === 0 && (
            <Text c="dimmed" size="sm" ta="center" py="xl">
              {t("empty")}
            </Text>
          )}
        </ListToolbar>
      )}

      {narrow ? (
        <Drawer
          opened={filterOpen}
          onClose={() => setFilterOpen(false)}
          title={t("feeds:filter.title")}
          position="bottom"
          size="65%"
        >
          <Stack gap="md">
            <Stack gap="xs">
              <Text size="sm" fw={600}>
                {t("detail.status")}
              </Text>
              <Group gap="xs" wrap="wrap">
                {statusChips}
              </Group>
            </Stack>
            <Stack gap="xs">
              <Text size="sm" fw={600}>
                {t("submit.typeLabel")}
              </Text>
              {typeFilter}
            </Stack>
            <PageSizeSelect
              sizeKey="tasks"
              onChanged={() => void navigate({ search: (prev) => ({ ...prev, page: 1 }) })}
            />
          </Stack>
        </Drawer>
      ) : null}
    </Stack>
  );
}
