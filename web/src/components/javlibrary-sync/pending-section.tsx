import { Button, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  decisionHistoryOptions,
  deleteDecisionHistoryMutation,
} from "@/client/@tanstack/react-query.gen";
import type { DecisionItem } from "@/client/types.gen";
import { ListPagination } from "@/components/common/list-pagination";
import { extractErrorMessage } from "@/lib/api-error";

const PAGE_SIZE = 20;

/** 已批准、还没写进账号的决定: 单列在差异页, 可展开看、可取消 (取消即清掉这条记录, 下次会再问). */
export function PendingSection({ total, onChanged }: { total: number; onChanged: () => void }) {
  const { t } = useTranslation(["settings", "common"]);
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState(1);
  const history = useQuery({
    ...decisionHistoryOptions({
      query: {
        group: "movie",
        status: "pending",
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    enabled: open && total > 0,
  });
  const cancel = useMutation({
    ...deleteDecisionHistoryMutation(),
    onSuccess: (result) => {
      notifications.show({
        color: "blue",
        message: t("javlibrarySync.history.cleared", { count: result.removed }),
      });
      setPage(1);
      onChanged();
    },
    onError: (err) =>
      notifications.show({
        color: "red",
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
      }),
  });
  if (total === 0) return null;
  // 同一部的同一种写入批准过几次 (落在两类里) 只写一次: 合成一行, 取消时一起取消
  const rows = (history.data?.groups ?? []).flatMap((group) => {
    const merged = new Map<string, DecisionItem[]>();
    for (const item of group.items) {
      const key = item.write ?? String(item.id);
      merged.set(key, [...(merged.get(key) ?? []), item]);
    }
    return [...merged.values()].map((items) => ({ items, first: items[0]! }));
  });
  return (
    <Stack gap={4}>
      <Group gap="xs" wrap="wrap">
        <Text size="sm">{t("javlibrarySync.pending.count", { count: total })}</Text>
        <Button size="compact-xs" variant="subtle" onClick={() => setOpen(!open)}>
          {open ? t("javlibrarySync.pending.hide") : t("javlibrarySync.pending.show")}
        </Button>
      </Group>
      {open && (
        <>
          {rows.map(({ items, first }) => (
            <Group key={first.id} gap="xs" wrap="wrap" pl="md">
              <Text size="xs">{first.number}</Text>
              <Text size="xs" c="dimmed">
                {items
                  .map(
                    (item) =>
                      `${t(`javlibrarySync.diffs.category.${item.category}`)} · ${t(`javlibrarySync.diffs.action.${item.action}`)}`,
                  )
                  .join(" / ")}
              </Text>
              <Button
                size="compact-xs"
                variant="default"
                disabled={cancel.isPending}
                aria-label={t("javlibrarySync.pending.cancelOne", { number: first.number })}
                onClick={() => cancel.mutate({ body: { ids: items.map((item) => item.id) } })}
              >
                {t("javlibrarySync.pending.cancel")}
              </Button>
            </Group>
          ))}
          <ListPagination
            totalPages={
              history.data ? Math.max(1, Math.ceil(history.data.total / PAGE_SIZE)) : page
            }
            page={page}
            onChange={setPage}
          />
        </>
      )}
    </Stack>
  );
}
