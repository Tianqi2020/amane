// (fork) 「设置 › 弃置与回收站」里的「清空回收站」: 逐个媒体库看批次数与占用, 确认后永久删除.
// 单个文件的查看与还原在「数据 › 回收站」, 这里只做清空.
import { Button, Group, ScrollArea, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getImageTrashQueryKey,
  getImageTrashSummaryOptions,
  getImageTrashSummaryQueryKey,
  listLibrariesOptions,
} from "@/client/@tanstack/react-query.gen";
import { purgeImageTrash } from "@/client/sdk.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { notificationColor } from "@/lib/ui-colors";
import { formatFileSize, isRecord } from "@/lib/utils";

/** 后端一次最多收这么多个批次名 (`IMAGE_TRASH_LIST_LIMIT`); 再多的下一次清. */
const PURGE_LIMIT = 5000;

/** 带上 HTTP 状态码抛出错误: 生成的调用只抛响应体, 「有任务在跑」要按 409 认, 不按报错文字认. */
async function purgeBatches(libraryId: number, batches: string[]) {
  const { data, error, response } = await purgeImageTrash({
    path: { library_id: libraryId },
    body: { batches },
    throwOnError: false,
  });
  if (data != null) return data;
  throw { ...(isRecord(error) ? error : {}), status: response?.status };
}

export function TrashEmptyCard() {
  const { t } = useTranslation("settings");
  const { data, isLoading } = useQuery(listLibrariesOptions());
  const libraries = data?.items ?? [];
  return (
    <Stack gap="xs" mb="md">
      <Text size="sm" fw={500}>
        {t("trashEmpty.title")}
      </Text>
      <Text size="xs" c="dimmed">
        {t("trashEmpty.hint")}
      </Text>
      {!isLoading && libraries.length === 0 ? (
        <Text size="sm" c="dimmed">
          {t("trashEmpty.noLibrary")}
        </Text>
      ) : (
        libraries.map((library) => <TrashRow key={library.id} library={library} />)
      )}
    </Stack>
  );
}

function TrashRow({ library }: { library: LibraryResponse }) {
  const { t } = useTranslation("settings");
  const path = { library_id: library.id };
  const summary = useQuery(getImageTrashSummaryOptions({ path }));
  const purge = useAppMutation({
    mutationOptions: {
      mutationFn: (batches: string[]) => purgeBatches(library.id, batches),
    },
    invalidates: [getImageTrashSummaryQueryKey({ path }), getImageTrashQueryKey({ path })],
    onSuccess: (result) => {
      const values = {
        name: library.name,
        batches: result.batches,
        size: formatFileSize(result.bytes),
      };
      const failed = result.failed?.length ?? 0;
      const message =
        failed > 0
          ? t("trashEmpty.partial", { ...values, failed, reason: result.failed?.[0] ?? "" })
          : t("trashEmpty.done", values);
      const kept = result.kept ?? 0;
      notifications.show({
        color: notificationColor(failed > 0 ? "warning" : "success"),
        message: kept > 0 ? `${message} ${t("trashEmpty.kept", { kept })}` : message,
      });
    },
    errorMessage: (error: unknown) =>
      // 同库的整理 / 删除任务持锁时后端返回 409, 什么都没删
      isRecord(error) && error.status === 409 ? t("trashEmpty.busy") : undefined,
  });
  const batches = summary.data?.batches ?? 0;
  const size = formatFileSize(summary.data?.bytes ?? 0);

  async function empty() {
    // 页面上的数字可能是缓存的: 弹确认框前重新统计, 列出的批次就是要清的全部
    const fresh = await summary.refetch();
    if (fresh.isError || fresh.data == null) {
      notifications.show({
        color: notificationColor("error"),
        message: t("trashEmpty.recountFailed", { name: library.name }),
      });
      return;
    }
    if (fresh.data.names.length === 0) return;
    const names = fresh.data.names.slice(0, PURGE_LIMIT);
    const ok = await confirm({
      title: t("trashEmpty.confirmTitle", { name: library.name }),
      message: (
        <Stack gap="xs">
          <Text size="sm">
            {t("trashEmpty.confirmMessage", {
              batches: names.length,
              size: formatFileSize(fresh.data.listed_bytes),
            })}
          </Text>
          <ScrollArea.Autosize mah={200}>
            {names.map((name) => (
              <Text key={name} size="xs" c="dimmed">
                {name}
              </Text>
            ))}
          </ScrollArea.Autosize>
        </Stack>
      ),
      confirmLabel: t("trashEmpty.button"),
    });
    if (ok) purge.mutate(names);
  }

  return (
    <Group justify="space-between" wrap="nowrap" gap="sm" data-testid={`trash-row-${library.id}`}>
      <Stack gap={0} miw={0}>
        <Text size="sm" truncate>
          {library.name}
        </Text>
        <Text size="xs" c={summary.isError ? "red" : "dimmed"}>
          {summary.isError
            ? t("trashEmpty.loadFailed")
            : summary.data == null
              ? t("trashEmpty.counting")
              : summary.data.root_missing
                ? t("trashEmpty.rootMissing")
                : batches === 0
                  ? t("trashEmpty.empty")
                  : t("trashEmpty.summary", { batches, size })}
        </Text>
      </Stack>
      <Button
        size="xs"
        color="red"
        variant="light"
        disabled={batches === 0}
        loading={purge.isPending}
        onClick={() => void empty()}
      >
        {t("trashEmpty.button")}
      </Button>
    </Group>
  );
}
