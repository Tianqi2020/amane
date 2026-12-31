import { Button, Group, Stack, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  generateLocalizedNamesMutation,
  listTasksQueryKey,
  localizedNameStatsOptions,
  refreshWikiLabelsMutation,
} from "@/client/@tanstack/react-query.gen";
import type { NameKind } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { extractErrorMessage } from "@/lib/api-error";
import { exhaustiveTuple } from "@/lib/exhaustive";
import { invalidateLocalizedNames } from "@/lib/localized-names";
import { notificationColor } from "@/lib/ui-colors";

const KIND_ORDER = exhaustiveTuple<NameKind>()("actor", "series", "studio", "publisher", "title");

/** 覆盖率表的列: 来历 (手动 / 公认 / 字形 / 机翻) + 机翻失败 + 还没生成. */
const COUNT_COLUMNS = ["manual", "recognized", "rule", "machine", "failed", "missing"] as const;

/**
 * 设置页「名称中文版」顶部的专属卡片: 各种类的覆盖率、立即生成、补抓维基上的中文名.
 * 开关与规则由下面的表单负责; 未启用时只给一句说明.
 */
export function NameZhCard() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const stats = useQuery({ ...localizedNameStatsOptions(), refetchInterval: 60_000 });
  const refresh = () => {
    invalidateLocalizedNames(queryClient);
    void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
  };
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: notificationColor("error"),
    });
  const generate = useMutation({
    ...generateLocalizedNamesMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("metadata:localizedNames.card.generateQueued"),
        color: notificationColor("submitted"),
      });
      refresh();
    },
    onError,
  });
  const wiki = useMutation({
    ...refreshWikiLabelsMutation(),
    onSuccess: (data) => {
      notifications.show({
        message: t("metadata:localizedNames.card.wikiQueued", { num: data.queued ?? 0 }),
        color: notificationColor(data.queued ? "submitted" : "info"),
      });
      refresh();
    },
    onError,
  });

  const data = stats.data;
  if (data && !data.enabled) {
    return (
      <Text size="sm" c="dimmed" mb="md">
        {t("metadata:localizedNames.card.disabled")}
      </Text>
    );
  }
  const kinds = KIND_ORDER.filter((kind) => data?.kinds?.[kind] != null);
  return (
    <Stack gap="sm" mb="md">
      <Text size="sm" fw={500}>
        {t("metadata:localizedNames.card.coverage")}
      </Text>
      {stats.isError && <QueryError error={stats.error} onRetry={() => void stats.refetch()} />}
      {kinds.length > 0 && (
        <Table.ScrollContainer minWidth={560}>
          <Table striped withTableBorder fz="xs" verticalSpacing={4}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("metadata:localizedNames.card.kind")}</Table.Th>
                <Table.Th ta="right">{t("metadata:localizedNames.card.names")}</Table.Th>
                {COUNT_COLUMNS.map((column) => (
                  <Table.Th key={column} ta="right">
                    {t(`metadata:localizedNames.card.columns.${column}`)}
                  </Table.Th>
                ))}
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {kinds.map((kind) => {
                const row = data?.kinds?.[kind];
                return (
                  <Table.Tr key={kind}>
                    <Table.Td>{t(`metadata:localizedNames.kinds.${kind}`)}</Table.Td>
                    <Table.Td ta="right">{row?.names ?? 0}</Table.Td>
                    {COUNT_COLUMNS.map((column) => (
                      <Table.Td key={column} ta="right">
                        {row?.counts?.[column] ?? 0}
                      </Table.Td>
                    ))}
                  </Table.Tr>
                );
              })}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      <Text size="xs" c="dimmed">
        {t("metadata:localizedNames.card.hint")}
      </Text>
      <Group gap="xs" wrap="wrap">
        <Button
          size="xs"
          loading={generate.isPending}
          disabled={data === undefined}
          onClick={() => generate.mutate({ body: { kinds: [], machine: true } })}
        >
          {t("metadata:localizedNames.card.generate")}
        </Button>
        <Button
          size="xs"
          variant="default"
          loading={wiki.isPending}
          disabled={data === undefined}
          onClick={() => wiki.mutate({})}
        >
          {t("metadata:localizedNames.card.wiki")}
        </Button>
      </Group>
    </Stack>
  );
}
