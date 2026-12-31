// (fork) 待确认删除的旧文件: 换包用的解密钥匙没导出过, 旧文件先留着. 导出钥匙后自己消失; 或在这里确认不导出也删.
import { Anchor, Button, Checkbox, Group, Paper, Stack, Table, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115RepackConfirmHoldsMutation,
  cloud115RepackKeyHoldsOptions,
} from "@/client/@tanstack/react-query.gen";
import type { Cloud115KeyHoldItem } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { formatFileSize } from "@/lib/utils";
import { REPACK_POLL_MS } from "./use-repack";
import { useRefreshCloud115 } from "./use-cloud115";

/** 一次确认最多这么多个 (接口的上限). */
const AT_ONCE = 1000;

/** 一行的标识: 同一个文件可能挂在两把钥匙下. */
const rowKey = (item: Cloud115KeyHoldItem) => `${item.file_id}:${item.key_id}`;

export function KeyHolds({ running }: { running: boolean }) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set());
  const query = useQuery({
    ...cloud115RepackKeyHoldsOptions(),
    refetchInterval: running ? REPACK_POLL_MS : false,
  });
  const confirmHolds = useAppMutation({
    mutationOptions: cloud115RepackConfirmHoldsMutation(),
    successToast: (data) => t("repack.holds.confirmed", { count: data.changed }),
    onSuccess: () => {
      setChosen(new Set());
      refresh();
    },
  });

  if (query.error) return <QueryError error={query.error} onRetry={() => void query.refetch()} />;
  const items = query.data?.items ?? [];
  if (items.length === 0) return null;
  const picked = items.filter((item) => chosen.has(rowKey(item)));
  const ask = (targets: Cloud115KeyHoldItem[]) => {
    const batch = targets.slice(0, AT_ONCE);
    void confirm({
      title: t("repack.holds.confirm"),
      message: t("repack.holds.confirmMessage", {
        count: batch.length,
        size: formatFileSize(batch.reduce((sum, item) => sum + item.size, 0)),
      }),
      confirmLabel: t("repack.holds.confirm"),
    }).then((ok) => {
      if (ok) {
        confirmHolds.mutate({
          body: { holds: batch.map(({ file_id, key_id }) => ({ file_id, key_id })) },
        });
      }
    });
  };

  return (
    <Paper withBorder p="md" data-testid="cloud115-key-holds" style={{ flexShrink: 0 }}>
      <Stack gap="xs">
        <Group justify="space-between" wrap="wrap">
          <Title order={5}>{t("repack.holds.title", { count: items.length })}</Title>
          <Button
            size="xs"
            variant="light"
            color="red"
            disabled={picked.length === 0}
            loading={confirmHolds.isPending}
            onClick={() => ask(picked)}
          >
            {t("repack.holds.confirmSelected", { count: picked.length })}
          </Button>
        </Group>
        <Text size="sm" c="dimmed">
          {t("repack.holds.hint")}{" "}
          <Anchor
            size="sm"
            renderRoot={(props) => (
              <Link
                {...props}
                to="/settings"
                search={{ section: "accounts", block: "discardPasswords" }}
              />
            )}
          >
            {t("repack.holds.export")}
          </Anchor>
        </Text>
        <Table.ScrollContainer minWidth={720} mah="16rem">
          <Table verticalSpacing={4}>
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={36}>
                  <Checkbox
                    size="xs"
                    aria-label={t("repack.holds.selectAll")}
                    checked={picked.length === items.length}
                    indeterminate={picked.length > 0 && picked.length < items.length}
                    onChange={(event) =>
                      setChosen(
                        new Set(
                          event.currentTarget.checked ? items.map(rowKey) : [],
                        ),
                      )
                    }
                  />
                </Table.Th>
                <Table.Th>{t("files.number")}</Table.Th>
                <Table.Th>{t("repack.holds.file")}</Table.Th>
                <Table.Th ta="right">{t("files.size")}</Table.Th>
                <Table.Th>{t("repack.key")}</Table.Th>
                <Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={rowKey(item)}>
                  <Table.Td>
                    <Checkbox
                      size="xs"
                      aria-label={t("repack.select", { name: item.path })}
                      checked={chosen.has(rowKey(item))}
                      onChange={(event) => {
                        const next = new Set(chosen);
                        if (event.currentTarget.checked) next.add(rowKey(item));
                        else next.delete(rowKey(item));
                        setChosen(next);
                      }}
                    />
                  </Table.Td>
                  <Table.Td style={{ whiteSpace: "nowrap" }}>{item.number ?? ""}</Table.Td>
                  <Table.Td>
                    <Text size="xs" style={{ overflowWrap: "anywhere" }}>
                      {item.path}
                    </Text>
                    {!item.background && (
                      <Text size="xs" c="dimmed">
                        {t("repack.holds.needsOrganize")}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td ta="right" style={{ whiteSpace: "nowrap" }}>
                    {formatFileSize(item.size)}
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs">{item.key_id}</Text>
                  </Table.Td>
                  <Table.Td ta="right">
                    <Button
                      size="compact-xs"
                      variant="subtle"
                      color="red"
                      onClick={() => ask([item])}
                    >
                      {t("repack.holds.confirmOne")}
                    </Button>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </Stack>
    </Paper>
  );
}
