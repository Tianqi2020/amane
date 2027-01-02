import { Badge, Button, Group, Paper, Stack, Switch, Text, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconClockPlay, IconCopy, IconPencil, IconPlus, IconTrash } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  createScheduleMutation,
  deleteScheduleMutation,
  getScheduleSchemaOptions,
  listSchedulesOptions,
  listSchedulesQueryKey,
  triggerScheduleMutation,
  updateScheduleMutation,
} from "@/client/@tanstack/react-query.gen";
import type { ScheduleCreateRequest, ScheduleResponse } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { FormModal } from "@/components/common/form-modal";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { CronPicker, CronSummary } from "@/components/cron-picker";
import { SchedulePayloadSummary } from "@/components/schedule/payload-view";
import { DiscriminatedSchemaForm } from "@/components/schema-form/discriminated-schema-form";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { DEFAULT_CRON, isUsableCron, utcExpressionToLocal } from "@/lib/cron";
import { ROUTINE_TYPES } from "@/lib/exhaustive-maps";
import { notificationColor, toneColor } from "@/lib/ui-colors";

/** (fork) 弹窗页脚的保存按钮通过表单 id 提交 SchemaForm 自带的 `<form>`. */
const CREATE_FORM_ID = "schedule-create-form";
const EDIT_FORM_ID = "schedule-edit-form";

/** (fork) 新建时默认不启用的类型 (与后端 `schedules.py` 一致). */
const DISABLED_BY_DEFAULT: ReadonlySet<string> = new Set(["actor_refresh", "series_refresh"]);
/** (fork) 新建表单的预填值: 海报超分默认只在夜里跑. */
const TYPE_DEFAULTS = { poster_upscale: { window_start: "02:00", window_end: "08:00" } };

/** 供选择器与预填使用的本机时间表达式: 旧计划 (cron_local 为假) 的 UTC 表达式先换算. */
function displayCron(schedule: ScheduleResponse): string {
  return schedule.cron_local ? schedule.cron : utcExpressionToLocal(schedule.cron);
}

/** (fork) 定时任务. 任务页的「定时任务」分页; 页头与分页切换由任务页外壳统一渲染, 这里只有工具栏行与列表. */
export function SchedulesPage() {
  const { t } = useTranslation(["schedules", "tasks", "common"]);
  const queryClient = useQueryClient();
  const query = useQuery(listSchedulesOptions());
  const { data, isLoading } = query;

  const [createOpen, setCreateOpen] = useState(false);
  const [name, setName] = useState("");
  const [cron, setCron] = useState(DEFAULT_CRON);
  const [initialSubmission, setInitialSubmission] = useState<ScheduleResponse["payload"]>();
  const [enabled, setEnabled] = useState(true);

  const [editing, setEditing] = useState<ScheduleResponse | null>(null);
  const [editName, setEditName] = useState("");
  const [editCron, setEditCron] = useState("");
  const [editInitialCron, setEditInitialCron] = useState("");
  const [editEnabled, setEditEnabled] = useState(true);

  const invalidate = () =>
    void queryClient.invalidateQueries({ queryKey: listSchedulesQueryKey() });

  const createMutation = useMutation({
    ...createScheduleMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("common:toast.scheduleCreated"),
        color: toneColor("success"),
      });
      setCreateOpen(false);
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: toneColor("danger"),
      }),
  });
  const updateMutation = useMutation({
    ...updateScheduleMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("common:toast.scheduleUpdated"),
        color: toneColor("success"),
      });
      setEditing(null);
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: toneColor("danger"),
      }),
  });
  const toggleMutation = useMutation({
    ...updateScheduleMutation(),
    onSuccess: invalidate,
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  const deleteMutation = useMutation({
    ...deleteScheduleMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("common:toast.scheduleDeleted"),
        color: toneColor("success"),
      });
      invalidate();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: toneColor("danger"),
      }),
  });
  const triggerMutation = useMutation({
    ...triggerScheduleMutation(),
    onSuccess: () =>
      notifications.show({
        message: t("common:toast.scheduleTriggered"),
        color: toneColor("progress"),
      }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: toneColor("danger"),
      }),
  });
  // (fork) 清理会删缺文件的记录和没人引用的资源文件: 立即执行先问.
  async function runNow(scheduleId: number, taskType: string) {
    if (taskType === "cleanup") {
      const ok = await confirm({
        title: t("actions.trigger"),
        message: t("actions.triggerCleanupConfirm"),
        confirmLabel: t("actions.trigger"),
      });
      if (!ok) return;
    }
    triggerMutation.mutate({ path: { schedule_id: scheduleId } });
  }

  function openCreate(source?: ScheduleResponse) {
    setName(source?.name ? t("common:copyName", { name: source.name }) : "");
    setCron(source ? displayCron(source) : DEFAULT_CRON);
    setInitialSubmission(source?.payload);
    setEnabled(source?.enabled ?? true);
    setCreateOpen(true);
  }

  function openEdit(schedule: ScheduleResponse) {
    const expression = displayCron(schedule);
    setEditing(schedule);
    setEditName(schedule.name ?? "");
    setEditCron(expression);
    setEditInitialCron(expression);
    setEditEnabled(schedule.enabled);
  }

  function submitEdit(submission: ScheduleCreateRequest["submission"]) {
    if (!editing) return;
    const cronChanged = editCron.trim() !== editInitialCron.trim();
    updateMutation.mutate({
      path: { schedule_id: editing.id },
      body: {
        name: editName.trim() || null,
        // 未改动时不提交 cron: 旧计划 (UTC 口径) 保持原样, 提交后才转为本机时间口径.
        ...(cronChanged ? { cron: editCron.trim() } : {}),
        enabled: editEnabled,
        submission,
      },
    });
  }

  async function handleDelete(scheduleId: number) {
    const ok = await confirm({
      title: t("confirm.deleteTitle"),
      message: t("confirm.deleteMessage"),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    deleteMutation.mutate({ path: { schedule_id: scheduleId } });
  }

  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Text size="sm" c="dimmed">
            {data === undefined && query.isError
              ? null
              : t("total", { count: data?.items.length ?? 0 })}
          </Text>
        }
        end={
          <Button leftSection={<IconPlus size={16} />} size="sm" onClick={() => openCreate()}>
            {t("newSchedule")}
          </Button>
        }
      />

      {query.isError && <QueryError error={query.error} onRetry={() => void query.refetch()} />}

      {!isLoading && !query.isError && (data?.items.length ?? 0) === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="xl">
          {t("empty")}
        </Text>
      )}

      <Stack gap="sm">
        {(data?.items ?? []).map((schedule) => (
          <Paper key={schedule.id} withBorder radius="md" p="md">
            <Group justify="space-between" wrap="wrap">
              <Group gap="sm">
                <div
                  style={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    background: schedule.enabled
                      ? "var(--mantine-color-teal-6)"
                      : "var(--mantine-color-gray-5)",
                  }}
                />
                <div>
                  <Text fw={600}>{schedule.name || t(`tasks:filters.${schedule.task_type}`)}</Text>
                  <Group gap="xs">
                    <CronSummary expression={schedule.cron} cronLocal={schedule.cron_local} />
                    <Text size="xs" c="dimmed" ff="monospace">
                      {schedule.cron_local
                        ? schedule.cron
                        : t("labels.utcCron", { cron: schedule.cron })}
                    </Text>
                    {schedule.enabled ? (
                      <Text size="xs" c="dimmed">
                        {t("labels.nextRun")}:{" "}
                        {schedule.next_run
                          ? new Date(schedule.next_run).toLocaleString()
                          : t("labels.never")}
                      </Text>
                    ) : (
                      <Text size="xs" c="dimmed">
                        {t("labels.disabled")}
                      </Text>
                    )}
                  </Group>
                </div>
              </Group>
              <Group gap={4} wrap="nowrap">
                <Switch
                  checked={schedule.enabled}
                  onChange={() =>
                    toggleMutation.mutate({
                      path: { schedule_id: schedule.id },
                      body: { enabled: !schedule.enabled },
                    })
                  }
                />
                <HintedActionIcon
                  variant="light"
                  label={t("actions.trigger")}
                  loading={triggerMutation.isPending}
                  onClick={() => void runNow(schedule.id, schedule.task_type)}
                >
                  <IconClockPlay size={16} />
                </HintedActionIcon>
                <HintedActionIcon
                  variant="light"
                  label={t("common:actions.edit")}
                  onClick={() => openEdit(schedule)}
                >
                  <IconPencil size={16} />
                </HintedActionIcon>
                <HintedActionIcon
                  variant="light"
                  label={t("common:actions.copyConfig")}
                  onClick={() => openCreate(schedule)}
                >
                  <IconCopy size={16} />
                </HintedActionIcon>
                <HintedActionIcon
                  variant="light"
                  color={toneColor("danger")}
                  label={t("common:actions.delete")}
                  loading={deleteMutation.isPending}
                  onClick={() => void handleDelete(schedule.id)}
                >
                  <IconTrash size={16} />
                </HintedActionIcon>
              </Group>
            </Group>
            <Group mt="xs" gap="xs" wrap="wrap">
              <Badge size="sm" variant="light">
                {t(`tasks:filters.${schedule.task_type}`)}
              </Badge>
              <SchedulePayloadSummary payload={schedule.payload} />
            </Group>
          </Paper>
        ))}
      </Stack>

      <FormModal
        opened={createOpen}
        onClose={() => setCreateOpen(false)}
        title={t("newSchedule")}
        externalFormId={CREATE_FORM_ID}
        onSubmit={() => undefined}
        submitting={createMutation.isPending}
        submitDisabled={!isUsableCron(cron)}
      >
        {createOpen && (
          <DiscriminatedSchemaForm
            types={ROUTINE_TYPES}
            defaultType={initialSubmission?.type ?? "cleanup"}
            initialSubmission={initialSubmission}
            typeDefaults={TYPE_DEFAULTS}
            active={createOpen}
            schemaQuery={getScheduleSchemaOptions()}
            saving={createMutation.isPending}
            submitDisabled={!isUsableCron(cron)}
            externalFormId={CREATE_FORM_ID}
            header={
              <Stack gap="md">
                <TextInput
                  label={t("fields.name")}
                  placeholder={t("fields.namePlaceholder")}
                  value={name}
                  onChange={(e) => setName(e.currentTarget.value)}
                />
                <CronPicker value={cron} onChange={setCron} />
                {initialSubmission != null && (
                  <Switch
                    label={t("fields.enabled")}
                    checked={enabled}
                    onChange={(event) => setEnabled(event.currentTarget.checked)}
                  />
                )}
              </Stack>
            }
            onSubmit={(submission) => {
              createMutation.mutate({
                body: {
                  name: name.trim() || null,
                  cron: cron.trim(),
                  // (fork) 新建「更新演员资料」「刷新系列清单」默认停用, 由用户在列表里打开; 复制已有计划时沿用开关.
                  enabled:
                    initialSubmission == null && DISABLED_BY_DEFAULT.has(submission.type)
                      ? false
                      : enabled,
                  // Schema 表单产出松散 Record; 此处桥接到 OpenAPI submission 联合.
                  // (fork) 海报超分清空时间窗时显式发 null, 否则后端会按默认值补上.
                  submission: (submission.type === "poster_upscale"
                    ? { window_start: null, window_end: null, ...submission }
                    : submission) as ScheduleCreateRequest["submission"],
                },
              });
            }}
          />
        )}
      </FormModal>

      <FormModal
        opened={editing != null}
        onClose={() => setEditing(null)}
        title={t("editSchedule")}
        externalFormId={EDIT_FORM_ID}
        onSubmit={() => undefined}
        submitting={updateMutation.isPending}
        submitDisabled={!isUsableCron(editCron)}
      >
        {editing != null && (
          <DiscriminatedSchemaForm
            key={editing.id}
            types={ROUTINE_TYPES}
            defaultType={editing.payload.type}
            initialSubmission={editing.payload}
            lockType
            active={editing != null}
            schemaQuery={getScheduleSchemaOptions()}
            saving={updateMutation.isPending}
            submitDisabled={!isUsableCron(editCron)}
            externalFormId={EDIT_FORM_ID}
            header={
              <Stack gap="md">
                <TextInput
                  label={t("fields.name")}
                  value={editName}
                  onChange={(e) => setEditName(e.currentTarget.value)}
                />
                <CronPicker key={editing.id} value={editCron} onChange={setEditCron} />
                <Switch
                  label={t("fields.enabled")}
                  checked={editEnabled}
                  onChange={(e) => setEditEnabled(e.currentTarget.checked)}
                />
                <Text size="xs" c="dimmed">
                  {t("fields.typeLocked", { type: t(`tasks:filters.${editing.task_type}`) })}
                </Text>
              </Stack>
            }
            onSubmit={(submission) =>
              // Schema 表单产出松散 Record; 此处桥接到 OpenAPI submission 联合.
              submitEdit(submission as ScheduleCreateRequest["submission"])
            }
          />
        )}
      </FormModal>
    </Stack>
  );
}
