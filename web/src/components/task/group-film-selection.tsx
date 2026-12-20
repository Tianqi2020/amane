/** (fork) 请求展开后逐部勾选取消: 顶层行的勾选状态、本页全选、取消所选 (连同排队 / 运行中的后续一起取消). */
import { Button, Checkbox, Group, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconPlayerStop } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { batchTasks } from "@/client/sdk.gen";
import type { TaskListItem } from "@/client/types.gen";
import type { TaskTreeSelection } from "@/components/task/task-tree";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { invalidateTaskGroupQueries, invalidateTaskQueries } from "@/lib/connection";
import { notificationColor } from "@/lib/ui-colors";

/** `/tasks/batch` 的 `task_ids` 上限. */
const BATCH_LIMIT = 1000;

/** 还有东西可取消: 自己在排队 / 在跑, 或后续 (整理、演员资料等) 还没做完. */
function isCancelable(task: TaskListItem): boolean {
  return (
    task.status === "queued" || task.status === "running" || (task.pending_descendants ?? 0) > 0
  );
}

export interface FilmSelection {
  selection: TaskTreeSelection;
  selected: ReadonlySet<number>;
  setSelected: (next: ReadonlySet<number>) => void;
}

/** 勾选状态跨页保留 (按任务 id), 取消成功后清空. */
export function useFilmSelection(): FilmSelection {
  const [selected, setSelected] = useState<ReadonlySet<number>>(() => new Set());
  return {
    selected,
    setSelected,
    selection: {
      selected,
      isSelectable: isCancelable,
      onToggle: (id) =>
        setSelected((prev) => {
          const next = new Set(prev);
          if (next.has(id)) next.delete(id);
          else next.add(id);
          return next;
        }),
    },
  };
}

export function FilmCancelBar({
  items,
  films,
}: {
  items: readonly TaskListItem[];
  films: FilmSelection;
}) {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  const [pending, setPending] = useState(false);
  const { selected, setSelected } = films;
  const selectable = items.filter(isCancelable);
  if (selectable.length === 0 && selected.size === 0) return null;
  const onPage = selectable.filter((task) => selected.has(task.id)).length;

  function togglePage() {
    const next = new Set(selected);
    if (onPage === selectable.length) selectable.forEach((task) => next.delete(task.id));
    else selectable.forEach((task) => next.add(task.id));
    setSelected(next);
  }

  async function cancelSelected() {
    const ids = [...selected];
    const ok = await confirm({
      title: t("groupCancel.selectedTitle"),
      message: t("groupCancel.selectedMessage", { count: ids.length }),
      confirmLabel: t("groupCancel.selectedConfirm"),
      cancelLabel: t("groupCancel.close"),
    });
    if (!ok) return;
    setPending(true);
    let affected = 0;
    try {
      for (let i = 0; i < ids.length; i += BATCH_LIMIT) {
        const { data } = await batchTasks({
          body: {
            action: "cancel",
            task_ids: ids.slice(i, i + BATCH_LIMIT),
            include_descendants: true,
          },
          throwOnError: true,
        });
        affected += data.affected ?? 0;
      }
      notifications.show({
        message: t("batch.cancel", { count: affected }),
        color: notificationColor("success"),
      });
      setSelected(new Set());
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      });
    } finally {
      setPending(false);
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    }
  }

  return (
    <Group gap="sm" wrap="wrap">
      <Checkbox
        size="xs"
        label={t("groupCancel.selectPage")}
        disabled={selectable.length === 0}
        checked={onPage > 0 && onPage === selectable.length}
        indeterminate={onPage > 0 && onPage < selectable.length}
        onChange={togglePage}
      />
      <Text size="xs" c="dimmed">
        {t("groupCancel.selectedCount", { count: selected.size })}
      </Text>
      <Button
        size="xs"
        variant="light"
        color="yellow"
        leftSection={<IconPlayerStop size={14} />}
        disabled={selected.size === 0}
        loading={pending}
        onClick={() => void cancelSelected()}
      >
        {t("groupCancel.cancelSelected")}
      </Button>
      {selected.size > 0 ? (
        <Button size="xs" variant="subtle" onClick={() => setSelected(new Set())}>
          {t("groupCancel.clearSelection")}
        </Button>
      ) : null}
    </Group>
  );
}
