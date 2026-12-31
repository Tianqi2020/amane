import { Alert, Button, Checkbox, Divider, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconHandStop } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getTaskWorkerOptions,
  getTaskWorkerQueryKey,
  listTasksOptions,
  releaseTaskTypesMutation,
} from "@/client/@tanstack/react-query.gen";
import type { TaskType } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { invalidateTaskQueries, invalidateTaskGroupQueries } from "@/lib/connection";
import { notificationColor } from "@/lib/ui-colors";

type HeldCount = { type: TaskType; count: number };

/** 任务页顶部提示: worker.held_types 里的类型不被认领; 按类型放行, 整理须单独放行并再确认 (整理会动文件). */
export function HeldBanner() {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  const { data: worker } = useQuery(getTaskWorkerOptions());
  const held = worker?.held_types ?? [];
  const [rows, setRows] = useState<HeldCount[] | null>(null);
  const [counting, setCounting] = useState(false);

  const label = (type: TaskType) => t(`tasks:filters.${type}`, { defaultValue: type });
  const showError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });

  const mutation = useMutation({
    ...releaseTaskTypesMutation(),
    onSuccess: (_res, vars) => {
      notifications.show({
        message: t("held.released", { types: vars.body.types.map(label).join(", ") }),
        color: notificationColor("success"),
      });
      setRows(null);
      void queryClient.invalidateQueries({ queryKey: getTaskWorkerQueryKey() });
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    },
    onError: showError,
  });

  if (held.length === 0) return null;

  const openRelease = async () => {
    // 点击时现数各类型排队中的任务数, 勾选框里写明将开始多少个.
    setCounting(true);
    try {
      setRows(
        await Promise.all(
          held.map(async (type) => {
            const res = await queryClient.fetchQuery({
              ...listTasksOptions({ query: { status: ["queued"], type: [type], limit: 1 } }),
              staleTime: 0,
            });
            return { type, count: res.total };
          }),
        ),
      );
    } catch (err) {
      showError(err);
    } finally {
      setCounting(false);
    }
  };

  const release = async (types: TaskType[]) => {
    if (types.includes("organize")) {
      const count = rows?.find((row) => row.type === "organize")?.count ?? 0;
      const ok = await confirm({
        title: t("held.confirmTitle"),
        message: t("held.confirmOrganize", { count }),
        confirmLabel: t("held.releaseOrganize"),
      });
      if (!ok) return;
    }
    mutation.mutate({ body: { types } });
  };

  return (
    <>
      <Alert color="yellow" icon={<IconHandStop size={16} />} mb="sm">
        <Group justify="space-between" wrap="nowrap">
          <Text size="sm" style={{ minWidth: 0 }}>
            {t("held.message", { types: held.map(label).join(", ") })}
          </Text>
          {/* (fork) 窄屏按钮不被压缩, 避免「放行」被截成「放1」. */}
          <Button
            size="xs"
            variant="light"
            style={{ flexShrink: 0, whiteSpace: "nowrap" }}
            loading={counting}
            onClick={() => void openRelease()}
          >
            {t("held.release")}
          </Button>
        </Group>
      </Alert>
      {rows && (
        <ReleaseDialog
          rows={rows}
          label={label}
          submitting={mutation.isPending}
          onClose={() => setRows(null)}
          onSubmit={(types) => void release(types)}
        />
      )}
    </>
  );
}

/** 勾选要放行的类型, 默认都不勾; 整理与其他类型互斥. */
function ReleaseDialog({
  rows,
  label,
  submitting,
  onClose,
  onSubmit,
}: {
  rows: HeldCount[];
  label: (type: TaskType) => string;
  submitting: boolean;
  onClose: () => void;
  onSubmit: (types: TaskType[]) => void;
}) {
  const { t } = useTranslation("tasks");
  const [checked, setChecked] = useState<Set<TaskType>>(() => new Set());
  const organize = rows.find((row) => row.type === "organize");
  const others = rows.filter((row) => row.type !== "organize");

  const toggle = (type: TaskType) =>
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(type)) next.delete(type);
      else if (type === "organize") return new Set<TaskType>([type]);
      else {
        next.delete("organize");
        next.add(type);
      }
      return next;
    });

  const box = (row: HeldCount) => (
    <Checkbox
      key={row.type}
      checked={checked.has(row.type)}
      onChange={() => toggle(row.type)}
      label={t("held.typeRow", { type: label(row.type), count: row.count })}
    />
  );

  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("held.confirmTitle")}
      size="simple"
      submitLabel={t("held.release")}
      submitting={submitting}
      submitDisabled={checked.size === 0}
      onSubmit={() => onSubmit(rows.map((row) => row.type).filter((type) => checked.has(type)))}
    >
      <Stack gap="xs">
        <Text size="sm">{t("held.pick")}</Text>
        {others.map(box)}
        {organize && (
          <>
            {others.length > 0 && <Divider />}
            {box(organize)}
            <Text size="xs" c="dimmed">
              {t("held.organizeHint")}
            </Text>
          </>
        )}
      </Stack>
    </FormModal>
  );
}
