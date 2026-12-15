import { Badge, Card, Collapse, Group, Stack, Table, Text, Title, Tooltip } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { listOutputsOptions } from "@/client/@tanstack/react-query.gen";
import { formatFileSize } from "@/lib/utils";

const STATUS_COLOR: Record<string, string> = {
  ok: "teal",
  missing: "red",
  modified: "yellow",
  replaced: "red",
  unreadable: "yellow",
};

/** 影片详情「已写到 NAS」: 这部片现在应在 NAS 上的文件 (清单里应有东西的当前行, 不含删除 / 挪走 / 撤回), 写它的任务号与最近一次核对的状态. 折叠, 展开才列表. */
export function OutputsPanel({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("dataUsage");
  const [open, setOpen] = useState(false);
  const { data } = useQuery({
    ...listOutputsOptions({ query: { metadata_id: metadataId, present_only: true, limit: 200 } }),
    retry: false,
  });
  const items = data?.items ?? [];
  if (items.length === 0) return null;
  const problems = items.filter((i) => i.check_status != null && i.check_status !== "ok").length;

  return (
    <Card withBorder padding="md" data-testid="outputs-panel">
      <Group
        justify="space-between"
        onClick={() => setOpen((v) => !v)}
        style={{ cursor: "pointer" }}
      >
        <Title order={4}>{t("outputs.detailTitle")}</Title>
        <Group gap="xs">
          <Badge variant="light" color="gray">
            {t("outputs.current", { value: data?.total ?? items.length })}
          </Badge>
          {problems > 0 ? (
            <Badge variant="light" color="red">
              {t("outputs.problems", { value: problems })}
            </Badge>
          ) : null}
        </Group>
      </Group>
      <Collapse expanded={open}>
        <Stack gap="xs" mt="sm">
          <Table withRowBorders={false} fz="xs">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("outputs.columns.path")}</Table.Th>
                <Table.Th>{t("outputs.columns.kind")}</Table.Th>
                <Table.Th>{t("outputs.columns.action")}</Table.Th>
                <Table.Th>{t("outputs.columns.size")}</Table.Th>
                <Table.Th>{t("outputs.columns.at")}</Table.Th>
                <Table.Th>{t("outputs.columns.task")}</Table.Th>
                <Table.Th>{t("outputs.columns.check")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td style={{ wordBreak: "break-all" }}>{item.path}</Table.Td>
                  <Table.Td>
                    {t(`outputs.kinds.${item.kind}`, { defaultValue: item.kind })}
                  </Table.Td>
                  <Table.Td>
                    {t(`outputs.actions.${item.action}`, { defaultValue: item.action })}
                    {item.test_mode ? ` (${t("outputs.testMode")})` : ""}
                  </Table.Td>
                  <Table.Td>{item.size != null ? formatFileSize(item.size) : "—"}</Table.Td>
                  <Table.Td>{new Date(item.at).toLocaleString()}</Table.Td>
                  <Table.Td>{item.task_id != null ? `#${item.task_id}` : "—"}</Table.Td>
                  <Table.Td>
                    {item.check_status ? (
                      <Tooltip label={item.check_detail} disabled={!item.check_detail}>
                        <Badge variant="light" color={STATUS_COLOR[item.check_status] ?? "gray"}>
                          {t(`outputs.status.${item.check_status}`, {
                            defaultValue: item.check_status,
                          })}
                        </Badge>
                      </Tooltip>
                    ) : (
                      <Text size="xs" c="dimmed">
                        {t("outputs.status.unchecked")}
                      </Text>
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Stack>
      </Collapse>
    </Card>
  );
}
