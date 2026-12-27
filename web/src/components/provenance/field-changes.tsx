/** (fork) 影片字段的改前改后 (程序与手改). */

import { Center, Loader, Stack, Table, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { filmFieldChangesOptions } from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { useRecordNames } from "@/components/undo/record-names";
import { operatorLabel } from "@/lib/operator-label";
import { isRecord } from "@/lib/utils";

/** 值写成人话: 列表用逗号连, 代号与开关换成界面上的叫法. */
function useShow() {
  const { t } = useTranslation("undo");
  const names = useRecordNames();
  return function show(field: string, value: unknown): string {
    if (value === null || value === undefined || value === "") return "-";
    if (typeof value === "boolean") return t(`bool.${value}`);
    if (Array.isArray(value)) return value.map((v) => show(field, v)).join(", ") || "-";
    if (isRecord(value)) {
      const parts = Object.entries(value).map(([key, v]) => `${key}: ${show(field, v)}`);
      return parts.join(", ") || "-";
    }
    return names.value(field, String(value));
  };
}

export function FieldChanges({ metadataId }: { metadataId: number }) {
  const { t, i18n } = useTranslation(["undo", "tasks"]);
  const { t: tUndo } = useTranslation("undo");
  const names = useRecordNames();
  const show = useShow();
  const { data, error, isPending, refetch } = useQuery(
    filmFieldChangesOptions({ path: { metadata_id: metadataId } }),
  );
  // (fork) 刷新失败时手头的旧数据照常列出, 错误摆在上面.
  const failure = error != null && (
    <QueryError error={error} title={t("fieldChanges.loadError")} onRetry={() => void refetch()} />
  );
  if (isPending) {
    return (
      <Center>
        <Loader size="sm" />
      </Center>
    );
  }
  if (data == null) return failure;
  if (data.items.length === 0) return failure || null;
  /** 来源是任务类型代号或 ``manual``; 手改记了操作者的显示是谁. */
  const sourceName = (source: string, operator?: string | null) => {
    if (source === "manual")
      return operator ? operatorLabel(tUndo, operator) : t("fieldChanges.manual");
    const key = `tasks:submit.types.${source}`;
    return i18n.exists(key as never) ? t(key as never) : t("fieldChanges.program");
  };
  return (
    <Stack gap="xs">
      {failure}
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
                <Table.Td>{new Date(item.changed_at).toLocaleString()}</Table.Td>
                <Table.Td>{names.column(item.field)}</Table.Td>
                <Table.Td style={{ wordBreak: "break-word" }}>
                  {show(item.field, item.before)}
                </Table.Td>
                <Table.Td style={{ wordBreak: "break-word" }}>
                  {show(item.field, item.after)}
                </Table.Td>
                <Table.Td>{sourceName(item.source, item.operator)}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </Stack>
  );
}
