/** (fork) 写请求总记录: 每个改动类接口请求一行 (含失败的), 能看出是界面点的还是脚本调的. */

import { Center, Group, Loader, Paper, Stack, Table, Text, TextInput } from "@mantine/core";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useNavigate, useSearch } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";

import { listOperationLogOptions } from "@/client/@tanstack/react-query.gen";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { ListPagination } from "@/components/common/list-pagination";
import { QueryError } from "@/components/common/query-error";
import { TabToolbar } from "@/components/common/tab-toolbar";
import { operatorLabel } from "@/lib/operator-label";

export const OPERATOR_FILTERS = ["all", "ui", "api", "automation"] as const;
type OperatorFilter = (typeof OPERATOR_FILTERS)[number];

const PREFIX: Record<OperatorFilter, string | undefined> = {
  all: undefined,
  ui: "ui",
  api: "api",
  automation: "api:browser-automation",
};
const PAGE_SIZE = 50;

/** 地址里的日期 (本地某天) 换成接口要的时刻. */
function dayBound(day: string | undefined, end: boolean): string | undefined {
  if (!day) return undefined;
  const at = new Date(`${day}T${end ? "23:59:59.999" : "00:00:00"}`);
  return Number.isNaN(at.getTime()) ? undefined : at.toISOString();
}

export function OperationLogPanel() {
  const { t } = useTranslation("undo");
  const navigate = useNavigate();
  const search = useSearch({ strict: false }) as {
    by?: OperatorFilter;
    from?: string;
    to?: string;
    page?: number;
  };
  const by = search.by ?? "all";
  const page = search.page ?? 1;
  const patch = (next: Record<string, string | number | undefined>) =>
    void navigate({
      to: ".",
      search: ((prev: Record<string, unknown>) => ({ ...prev, ...next })) as never,
      replace: true,
    });

  const list = useQuery({
    ...listOperationLogOptions({
      query: {
        operator: PREFIX[by],
        since: dayBound(search.from, false),
        until: dayBound(search.to, true),
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
      },
    }),
    placeholderData: keepPreviousData,
  });
  const total = list.data?.total ?? 0;
  const filtered = by !== "all" || !!search.from || !!search.to;

  return (
    <Stack gap="md">
      <TabToolbar
        start={
          <Group gap="sm" wrap="wrap">
            {list.data != null ? (
              <Text size="sm" c="dimmed">
                {t("operations.total", { total })}
              </Text>
            ) : null}
            <EnumToggle
              options={OPERATOR_FILTERS}
              value={by}
              getLabel={(v) => t(`operations.by.${v}`)}
              onChange={(v) => patch({ by: v === "all" ? undefined : v, page: undefined })}
            />
            <TextInput
              type="date"
              aria-label={t("operations.from")}
              value={search.from ?? ""}
              onChange={(e) => patch({ from: e.currentTarget.value || undefined, page: undefined })}
            />
            <TextInput
              type="date"
              aria-label={t("operations.to")}
              value={search.to ?? ""}
              onChange={(e) => patch({ to: e.currentTarget.value || undefined, page: undefined })}
            />
          </Group>
        }
      />
      {list.error != null ? (
        <QueryError error={list.error} onRetry={() => void list.refetch()} />
      ) : null}
      {list.isPending ? (
        <Center py="xl">
          <Loader size="sm" />
        </Center>
      ) : null}
      {list.data?.items.length === 0 ? (
        filtered ? (
          <EmptyState
            variant="filtered"
            onClearFilters={() =>
              patch({ by: undefined, from: undefined, to: undefined, page: undefined })
            }
          />
        ) : (
          <EmptyState message={t("empty")} />
        )
      ) : null}
      {(list.data?.items.length ?? 0) > 0 ? (
        <Paper withBorder radius="md" p="md">
          <Table.ScrollContainer minWidth={640}>
            <Table fz="sm">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th>{t("operations.time")}</Table.Th>
                  <Table.Th>{t("operations.operator")}</Table.Th>
                  <Table.Th>{t("operations.request")}</Table.Th>
                  <Table.Th>{t("operations.status")}</Table.Th>
                  <Table.Th>{t("operations.client")}</Table.Th>
                  <Table.Th>{t("operations.approval")}</Table.Th>
                </Table.Tr>
              </Table.Thead>
              <Table.Tbody>
                {list.data?.items.map((item) => (
                  <Table.Tr key={item.id}>
                    <Table.Td>{new Date(item.at).toLocaleString()}</Table.Td>
                    <Table.Td>{operatorLabel(t, item.operator)}</Table.Td>
                    <Table.Td style={{ wordBreak: "break-all" }}>
                      {item.method} {item.path}
                    </Table.Td>
                    <Table.Td>{item.status}</Table.Td>
                    <Table.Td>{item.client ?? t("operations.local")}</Table.Td>
                    <Table.Td style={{ wordBreak: "break-word" }}>{item.approval}</Table.Td>
                  </Table.Tr>
                ))}
              </Table.Tbody>
            </Table>
          </Table.ScrollContainer>
        </Paper>
      ) : null}
      <ListPagination
        totalPages={Math.ceil(total / PAGE_SIZE)}
        page={page}
        onChange={(next) => patch({ page: next === 1 ? undefined : next })}
      />
    </Stack>
  );
}
