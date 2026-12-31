import { Button, Group, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { listRejudgeLogQueryKey } from "@/client/@tanstack/react-query.gen";
import { undoRejudgeLog } from "@/client/sdk.gen";
import type { RejudgeKind } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";
import { loadRejudgeLog } from "./rejudge-log-batch";
import { invalidateReviewQueries, RejudgeHttpError } from "./use-rejudge";

/**
 * 已处理行上的「重审: <原因>」小字与「恢复待审」按钮. 只有该行存在未撤销的重审日志才显示;
 * 调用方只在行已被重审处理过时渲染它 (避免每行都查日志).
 */
export function RejudgeNote({ kind, rowId }: { kind: RejudgeKind; rowId: number }) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: listRejudgeLogQueryKey({ query: { kind, row_id: rowId } }),
    queryFn: () => loadRejudgeLog(kind, rowId),
  });
  const entry = (data ?? []).find((i) => i.undone_at == null);
  const undo = useMutation({
    mutationFn: async (logId: number) => {
      const res = await undoRejudgeLog({ path: { log_id: logId } });
      if (res.error != null) throw new RejudgeHttpError(res.response?.status ?? 0, res.error);
    },
    onSuccess: () => {
      notifications.show({ message: t("rejudge.restored"), color: notificationColor("success") });
      invalidateReviewQueries(queryClient);
    },
    onError: (err) => {
      invalidateReviewQueries(queryClient);
      notifications.show({
        message:
          err instanceof RejudgeHttpError && err.status === 409
            ? t("rejudge.undoConflict")
            : extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      });
    },
  });
  if (entry == null) return null;
  return (
    <Group gap="xs" wrap="nowrap" align="flex-start">
      <Text size="xs" c="dimmed" style={{ minWidth: 0, wordBreak: "break-word" }}>
        {t("rejudge.note", { reason: entry.reason })}
      </Text>
      <Button
        size="compact-xs"
        variant="default"
        style={{ flexShrink: 0 }}
        loading={undo.isPending}
        onClick={() => undo.mutate(entry.id)}
      >
        {t("rejudge.restore")}
      </Button>
    </Group>
  );
}
