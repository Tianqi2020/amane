import { Badge, Button, Group, Paper, Stack, Table, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  checkOutputsMutation,
  listOutputsOptions,
  outputsSummaryOptions,
  outputsSummaryQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { OutputSortField } from "@/client/types.gen";
import { ListPagination } from "@/components/common/list-pagination";
import { SortableTh } from "@/components/common/sortable-th";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractErrorMessage } from "@/lib/api-error";
import { useLocalSort } from "@/lib/table-sort";
import { toneColor } from "@/lib/ui-colors";

const PROBLEM_PAGE_SIZE = 50;
// (fork) 排序字段即接口的 OutputSortField; 服务端分页, 排序交给接口.
type SortField = OutputSortField;

/** 成果清单 (第三层): 总条数、没记进清单的次数、最近一次核对结果、问题明细 (分页), 以及发起只读核对. */
export function OutputsCard() {
  const { t } = useTranslation("dataUsage");
  const { data, error } = useQuery(outputsSummaryOptions());
  const check = useAppMutation({
    mutationOptions: checkOutputsMutation(),
    invalidates: [outputsSummaryQueryKey()],
    successToast: t("outputs.checkStarted"),
  });

  const last = data?.last_check?.result;
  const problems = last ? (last.missing ?? 0) + (last.modified ?? 0) + (last.replaced ?? 0) : 0;
  const unrecorded = data?.unrecorded_since_check ?? data?.unrecorded ?? 0;
  const [detailOpen, setDetailOpen] = useState(false);

  return (
    <Paper withBorder p="md" data-testid="outputs-card">
      <Stack gap="xs">
        <Group justify="space-between">
          <Title order={4}>{t("outputs.title")}</Title>
          <Badge variant="light" color={toneColor("neutral")}>
            {t("outputs.current", { value: data?.current ?? 0 })}
          </Badge>
        </Group>
        <Text size="sm" c="dimmed">
          {t("outputs.hint")}
        </Text>
        {error ? (
          <Text c={toneColor("danger")} size="sm">
            {extractErrorMessage(error, t("outputs.loadError"))}
          </Text>
        ) : null}
        {data && !data.enabled ? (
          <Text size="sm" c={toneColor("warning")}>
            {t("outputs.disabled")}
          </Text>
        ) : null}
        {unrecorded > 0 ? (
          <Text size="sm" c={toneColor("danger")} data-testid="outputs-unrecorded">
            {t("outputs.unrecorded", {
              value: unrecorded,
              total: data?.unrecorded ?? unrecorded,
            })}
          </Text>
        ) : null}
        {last ? (
          <Group gap="xs">
            <Badge variant="light" color={toneColor("success")}>
              {t("outputs.ok", { value: last.ok ?? 0 })}
            </Badge>
            <Badge
              variant="light"
              color={problems > 0 ? toneColor("danger") : toneColor("neutral")}
            >
              {t("outputs.problems", { value: problems })}
            </Badge>
            {(last.unreadable ?? 0) > 0 ? (
              <Badge variant="light" color={toneColor("warning")}>
                {t("outputs.unreadable", { value: last.unreadable ?? 0 })}
              </Badge>
            ) : null}
            <Text size="xs" c="dimmed">
              {t("outputs.lastCheck", {
                value: last.scanned ?? 0,
                at: data?.last_check?.finished_at
                  ? new Date(data.last_check.finished_at).toLocaleString()
                  : "—",
              })}
            </Text>
            <Text size="xs" component={Link} to="/tasks">
              {t("outputs.viewTasks")}
            </Text>
          </Group>
        ) : (
          <Text size="xs" c="dimmed">
            {t("outputs.neverChecked")}
          </Text>
        )}
        {detailOpen ? <ProblemDetails /> : null}
        <Group>
          <Button
            size="xs"
            variant="light"
            loading={check.isPending}
            disabled={!data?.enabled || (data?.current ?? 0) === 0}
            onClick={() => check.mutate({ body: {} })}
          >
            {t("outputs.check")}
          </Button>
          {last && problems + (last.unreadable ?? 0) > 0 ? (
            <Button
              size="xs"
              variant="subtle"
              onClick={() => setDetailOpen((v) => !v)}
              data-testid="outputs-problems-toggle"
            >
              {detailOpen ? t("outputs.problemsHide") : t("outputs.problemsDetail")}
            </Button>
          ) : null}
        </Group>
      </Stack>
    </Paper>
  );
}

/** 最近一次核对出问题的文件 (含读不到的), 走 GET /outputs?check_status=problem 分页; 任务结果里只列前 200 条, 这里是全部. */
function ProblemDetails() {
  const { t } = useTranslation("dataUsage");
  const [page, setPage] = useState(1);
  const { sortBy, order, onSort: toggleSort } = useLocalSort<SortField>();
  const onSort = (field: SortField) => {
    toggleSort(field);
    setPage(1);
  };
  const { data } = useQuery({
    ...listOutputsOptions({
      query: {
        check_status: "problem",
        limit: PROBLEM_PAGE_SIZE,
        offset: (page - 1) * PROBLEM_PAGE_SIZE,
        sort: sortBy,
        order,
      },
    }),
    retry: false,
  });
  const items = data?.items ?? [];
  if (data && items.length === 0) {
    return (
      <Text size="xs" c="dimmed">
        {t("outputs.problemsEmpty")}
      </Text>
    );
  }
  return (
    <Stack gap="xs" data-testid="outputs-problems">
      <Table withRowBorders={false} fz="xs">
        <Table.Thead>
          <Table.Tr>
            <SortableTh
              field="path"
              label={t("outputs.columns.path")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="kind"
              label={t("outputs.columns.kind")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="check_status"
              label={t("outputs.columns.check")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="check_detail"
              label={t("outputs.columns.detail")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {items.map((item) => (
            <Table.Tr key={item.id}>
              <Table.Td style={{ wordBreak: "break-all" }}>{item.path}</Table.Td>
              <Table.Td>{t(`outputs.kinds.${item.kind}`, { defaultValue: item.kind })}</Table.Td>
              <Table.Td>
                {item.check_status
                  ? t(`outputs.status.${item.check_status}`, {
                      defaultValue: item.check_status,
                    })
                  : "—"}
              </Table.Td>
              <Table.Td style={{ wordBreak: "break-all", whiteSpace: "pre-wrap" }}>
                {item.check_detail ?? ""}
              </Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      <ListPagination
        totalPages={Math.max(1, Math.ceil((data?.total ?? 0) / PROBLEM_PAGE_SIZE))}
        page={page}
        onChange={setPage}
      />
    </Stack>
  );
}
