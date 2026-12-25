/** (fork) 批量操作的提示里直接撤销: 批次号在应答头 `X-Undo-Batch`, 点「撤销」整批恢复. */

import { Button, Group, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";
import { useTranslation } from "react-i18next";

import { restoreUndoBatch } from "@/client/sdk.gen";
import { extractErrorMessage } from "@/lib/api-error";

/** 生成的 mutation 只给应答体; 经它拿到应答头里的批次号 (什么都没改时没有). */
export async function withUndoBatch<T extends object>(
  call: Promise<{ data: T; response: Response }>,
): Promise<T & { undoBatch?: string }> {
  const { data, response } = await call;
  return { ...data, undoBatch: response.headers.get("X-Undo-Batch") ?? undefined };
}

export function useUndoToast() {
  const { t } = useTranslation("undo");
  const queryClient = useQueryClient();

  return useCallback(
    (message: string, color: string, batch: string | undefined) => {
      if (!batch) {
        notifications.show({ message, color });
        return;
      }
      const id = `undo-${batch}`;
      async function undo(target: string) {
        notifications.hide(id);
        try {
          const { data } = await restoreUndoBatch({ path: { batch: target }, throwOnError: true });
          const complete = data.missing.length === 0 && data.skipped.length === 0;
          notifications.show({
            message: t(complete ? "toast.done" : "toast.partial", { value: data.restored }),
            color: complete ? "teal" : "yellow",
          });
        } catch (error) {
          notifications.show({ message: extractErrorMessage(error, t("failed")), color: "red" });
        }
        void queryClient.invalidateQueries();
      }
      notifications.show({
        id,
        color,
        autoClose: 10_000,
        message: (
          <Group justify="space-between" wrap="nowrap">
            <Text size="sm">{message}</Text>
            <Button
              size="compact-sm"
              variant="light"
              style={{ flexShrink: 0 }}
              onClick={() => void undo(batch as string)}
            >
              {t("toast.undo")}
            </Button>
          </Group>
        ),
      });
    },
    [t, queryClient],
  );
}
