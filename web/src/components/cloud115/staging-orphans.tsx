// (fork, Q511) 打包暂存里没人认领的包: 点了才向 115 查; 用户看过确认后删进 115 回收站.
import { Button, Group, Paper, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115DeleteStagingOrphansMutation,
  cloud115StagingOrphansOptions,
} from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { formatFileSize } from "@/lib/utils";

export function StagingOrphans() {
  const { t } = useTranslation("cloud115");
  const [asked, setAsked] = useState(false);
  const query = useQuery({ ...cloud115StagingOrphansOptions(), enabled: asked });
  const remove = useAppMutation({
    mutationOptions: cloud115DeleteStagingOrphansMutation(),
    successToast: (data) => t("orphans.deleted", { count: data.deleted.length }),
    onSuccess: () => void query.refetch(),
  });
  const items = query.data?.items ?? [];
  const ask = () =>
    void confirm({
      title: t("orphans.delete"),
      message: t("orphans.confirm", {
        count: items.length,
        size: formatFileSize(items.reduce((sum, item) => sum + item.size, 0)),
      }),
      confirmLabel: t("orphans.delete"),
    }).then((ok) => {
      if (ok) remove.mutate({ body: { ids: items.slice(0, 1000).map((item) => item.id) } });
    });

  return (
    <Paper withBorder p="sm" data-testid="cloud115-staging-orphans" style={{ flexShrink: 0 }}>
      <Stack gap="xs">
        <Group justify="space-between" wrap="wrap">
          <Text size="sm">{t("orphans.title")}</Text>
          <Group gap="xs">
            <Button
              size="xs"
              variant="default"
              loading={query.isFetching}
              onClick={() => (asked ? void query.refetch() : setAsked(true))}
            >
              {t("orphans.look")}
            </Button>
            {items.length > 0 ? (
              <Button
                size="xs"
                variant="light"
                color="red"
                loading={remove.isPending}
                onClick={ask}
              >
                {t("orphans.delete")}
              </Button>
            ) : null}
          </Group>
        </Group>
        {query.error ? (
          <QueryError error={query.error} onRetry={() => void query.refetch()} />
        ) : null}
        {query.data && items.length === 0 ? (
          <Text size="sm" c="dimmed">
            {t("orphans.none")}
          </Text>
        ) : null}
        {items.length > 0 ? (
          <Stack gap={2} mah="12rem" style={{ overflowY: "auto" }}>
            {items.map((item) => (
              <Text key={item.id} size="xs">
                {item.name} · {formatFileSize(item.size)}
              </Text>
            ))}
          </Stack>
        ) : null}
      </Stack>
    </Paper>
  );
}
