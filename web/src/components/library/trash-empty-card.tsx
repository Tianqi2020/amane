// (fork) 「设置 › 弃置与回收站」里的「清空回收站」: 逐个媒体库看批次数与占用, 确认后永久删除.
// 单个文件的查看与还原在「数据 › 回收站」, 这里只做清空.
import { Button, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getImageTrashQueryKey,
  getImageTrashSummaryOptions,
  getImageTrashSummaryQueryKey,
  listLibrariesOptions,
  purgeImageTrashMutation,
} from "@/client/@tanstack/react-query.gen";
import type { LibraryResponse } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { notificationColor } from "@/lib/ui-colors";
import { formatFileSize, isRecord } from "@/lib/utils";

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
    mutationOptions: purgeImageTrashMutation(),
    invalidates: [getImageTrashSummaryQueryKey({ path }), getImageTrashQueryKey({ path })],
    onSuccess: (result) => {
      const values = {
        name: library.name,
        batches: result.batches,
        size: formatFileSize(result.bytes),
      };
      const failed = result.failed?.length ?? 0;
      notifications.show({
        color: notificationColor(failed > 0 ? "warning" : "success"),
        message:
          failed > 0
            ? t("trashEmpty.partial", { ...values, failed, reason: result.failed?.[0] ?? "" })
            : t("trashEmpty.done", values),
      });
    },
    errorMessage: (error: unknown) =>
      // 同库的整理 / 删除任务持锁时后端返回 409, 什么都没删
      isRecord(error) && typeof error.detail === "string" && error.detail.includes("任务正在执行")
        ? t("trashEmpty.busy")
        : undefined,
  });
  const batches = summary.data?.batches ?? 0;
  const size = formatFileSize(summary.data?.bytes ?? 0);

  async function empty() {
    const ok = await confirm({
      title: t("trashEmpty.confirmTitle", { name: library.name }),
      message: t("trashEmpty.confirmMessage", { batches, size }),
      confirmLabel: t("trashEmpty.button"),
    });
    if (ok) purge.mutate({ path, body: { all: true } });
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
