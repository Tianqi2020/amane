import { Badge, Card, Collapse, Group, Table, Text, Title, Tooltip } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { lineageMovieOptions } from "@/client/@tanstack/react-query.gen";
import { BARRED_VERDICTS, useLineageLabels } from "./lineage-labels";

function shown(value: unknown): string {
  if (value == null) return "—";
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** 影片详情「字段来源」: 每个字段、每张图的来源站、判定和依据; 悬停看依据. */
export function LineagePanel({ metadataId }: { metadataId: number }) {
  const { t } = useTranslation("lineage");
  const labels = useLineageLabels();
  const [open, setOpen] = useState(false);
  const { data, isLoading } = useQuery({
    ...lineageMovieOptions({ path: { metadata_id: metadataId } }),
    enabled: open,
    retry: false,
  });

  return (
    <Card withBorder radius="md" p="md">
      <Group
        justify="space-between"
        style={{ cursor: "pointer" }}
        onClick={() => setOpen((v) => !v)}
      >
        <Title order={5}>{t("panel.title")}</Title>
        <Text size="sm" c="dimmed">
          {open ? t("panel.hide") : t("panel.show")}
        </Text>
      </Group>
      <Collapse expanded={open}>
        {isLoading && (
          <Text size="sm" c="dimmed" mt="sm">
            {t("panel.loading")}
          </Text>
        )}
        {data && data.fields.length === 0 && (
          <Text size="sm" c="dimmed" mt="sm">
            {t("panel.empty")}
          </Text>
        )}
        {data && data.fields.length > 0 && (
          <Table mt="sm" withRowBorders verticalSpacing={4} fz="sm">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("col.field")}</Table.Th>
                <Table.Th>{t("col.value")}</Table.Th>
                <Table.Th>{t("col.source")}</Table.Th>
                <Table.Th>{t("col.verdict")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {data.fields.map((row) => (
                <Table.Tr key={`${row.field}-${row.group ?? ""}-${row.item_index}`}>
                  <Table.Td>
                    {row.field}
                    {row.group ? ` · ${row.group}` : ""}
                    {row.item_index > 0 ? ` #${row.item_index + 1}` : ""}
                  </Table.Td>
                  <Table.Td style={{ maxWidth: 360, wordBreak: "break-all" }}>
                    {shown(row.value)}
                  </Table.Td>
                  <Table.Td>
                    <Tooltip label={row.basis ?? t("panel.noBasis")} withArrow>
                      <span>
                        {row.origin === "site"
                          ? (row.source_key ?? "—")
                          : labels.origin(row.origin)}
                      </span>
                    </Tooltip>
                    {row.locked && (
                      <Badge ml={6} size="xs" variant="light" color="gray">
                        {t("panel.locked")}
                      </Badge>
                    )}
                  </Table.Td>
                  <Table.Td>
                    {row.verdict && (
                      <Badge
                        size="sm"
                        variant="light"
                        color={
                          BARRED_VERDICTS.has(row.verdict)
                            ? "red"
                            : row.verdict === "demoted"
                              ? "yellow"
                              : "green"
                        }
                      >
                        {labels.verdict(row.verdict)}
                      </Badge>
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        )}
      </Collapse>
    </Card>
  );
}
