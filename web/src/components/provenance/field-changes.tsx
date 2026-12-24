/** (fork) 影片字段的改前改后 (程序与手改). */

import { Stack, Table, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { filmFieldChangesOptions } from "@/client/@tanstack/react-query.gen";

function show(value: unknown): string {
  if (value === null || value === undefined || value === "") return "-";
  return typeof value === "string" ? value : JSON.stringify(value);
}

export function FieldChanges({ metadataId }: { metadataId: number }) {
  const { t, i18n } = useTranslation("undo");
  const { data } = useQuery(filmFieldChangesOptions({ path: { metadata_id: metadataId } }));
  if (!data || data.items.length === 0) return null;
  return (
    <Stack gap="xs">
      <Text fw={600}>{t("fieldChanges.title")}</Text>
      <Table.ScrollContainer minWidth={420}>
        <Table verticalSpacing={4} fz="xs">
          <Table.Thead>
            <Table.Tr>
              <Table.Th>{t("fieldChanges.time")}</Table.Th>
              <Table.Th>{t("fieldChanges.field")}</Table.Th>
              <Table.Th>{t("fieldChanges.before")}</Table.Th>
              <Table.Th>{t("fieldChanges.after")}</Table.Th>
              <Table.Th>{t("fieldChanges.source")}</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {data.items.map((item, index) => (
              <Table.Tr key={`${item.changed_at}-${item.field}-${index}`}>
                <Table.Td>{new Date(item.changed_at).toLocaleString(i18n.language)}</Table.Td>
                <Table.Td>{item.field}</Table.Td>
                <Table.Td style={{ wordBreak: "break-word" }}>{show(item.before)}</Table.Td>
                <Table.Td style={{ wordBreak: "break-word" }}>{show(item.after)}</Table.Td>
                <Table.Td>{item.source}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </Stack>
  );
}
