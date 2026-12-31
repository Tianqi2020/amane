import { Badge, Button, Checkbox, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  decisionHistoryOptions,
  deleteDecisionHistoryMutation,
} from "@/client/@tanstack/react-query.gen";
import type { DecisionGroup, HistoryGroupBy } from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { ListPagination } from "@/components/common/list-pagination";
import { useDecisionErrorText } from "@/components/javlibrary-sync/history-labels";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

const PAGE_SIZE = 20;

function badgeColor(item: { status: string; error?: string | null }) {
  if (item.error === "cancel_too_late") return "orange";
  return item.status === "failed" ? "red" : "gray";
}

/** 决定历史: 按影片 / 批次 / 天分组, 可按组清除或全部清除 (清掉后下次再问; 清掉待执行的等于取消). */
export function HistoryModal({
  opened,
  onClose,
  onChanged,
}: {
  opened: boolean;
  onClose: () => void;
  onChanged: () => void;
}) {
  const { t } = useTranslation(["settings", "common"]);
  const errorText = useDecisionErrorText();
  const [group, setGroup] = useState<HistoryGroupBy>("batch");
  const [onlyPending, setOnlyPending] = useState(false);
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [tzOffset] = useState(() => -new Date().getTimezoneOffset());
  const history = useQuery({
    ...decisionHistoryOptions({
      query: {
        group,
        tz_offset: tzOffset,
        status: onlyPending ? "pending" : undefined,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
    enabled: opened,
  });
  const data = history.data;
  const groups = data?.groups ?? [];
  const reset = () => {
    setPage(1);
    setSelected(new Set());
  };
  const remove = useMutation({
    ...deleteDecisionHistoryMutation(),
    onSuccess: (result) => {
      notifications.show({
        color: "blue",
        message: t("javlibrarySync.history.cleared", { count: result.removed }),
      });
      setSelected(new Set());
      onChanged();
    },
    onError: (err) =>
      notifications.show({
        color: "red",
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
      }),
  });
  const clearSelected = () => {
    // 只清列表里看得到的: 「只看待执行」时按 id 清, 不连带清掉组里别的记录.
    const ids = groups
      .filter((entry) => selected.has(entry.key))
      .flatMap((entry) => entry.items.map((item) => item.id));
    remove.mutate({ body: { ids } });
  };
  const clearAll = () => {
    void confirm({
      title: t("javlibrarySync.history.clearAll"),
      message: t("javlibrarySync.history.hint"),
      confirmLabel: t("javlibrarySync.history.clearAll"),
    }).then((ok) => {
      if (ok) remove.mutate({ body: { all: true } });
    });
  };
  const allOnPage = groups.length > 0 && groups.every((entry) => selected.has(entry.key));
  const toggle = (key: string) => {
    const next = new Set(selected);
    if (!next.delete(key)) next.add(key);
    setSelected(next);
  };
  const heading = (entry: DecisionGroup) =>
    group === "batch" ? new Date(entry.decided_at).toLocaleString() : entry.key;

  return (
    <FormModal opened={opened} onClose={onClose} title={t("javlibrarySync.history.title")}>
      <Stack gap="xs">
        <Text size="xs" c="dimmed">
          {t("javlibrarySync.history.hint")}
        </Text>
        <EnumToggle<HistoryGroupBy>
          options={["movie", "batch", "day"]}
          value={group}
          onChange={(next) => {
            setGroup(next);
            reset();
          }}
          getLabel={(name) => t(`javlibrarySync.history.group.${name}`)}
        />
        <Checkbox
          size="xs"
          label={t("javlibrarySync.history.onlyPending")}
          checked={onlyPending}
          onChange={(event) => {
            setOnlyPending(event.currentTarget.checked);
            reset();
          }}
        />
        <Group gap="xs" wrap="wrap">
          <Checkbox
            size="xs"
            label={t("javlibrarySync.history.selectAll")}
            checked={allOnPage}
            disabled={groups.length === 0}
            onChange={() =>
              setSelected(allOnPage ? new Set() : new Set(groups.map((entry) => entry.key)))
            }
          />
          <Button
            size="xs"
            variant="default"
            disabled={selected.size === 0}
            loading={remove.isPending}
            onClick={clearSelected}
          >
            {t("javlibrarySync.history.clearSelected")}
          </Button>
          <Button
            size="xs"
            variant="default"
            color="red"
            disabled={(data?.total ?? 0) === 0 || remove.isPending}
            onClick={clearAll}
          >
            {t("javlibrarySync.history.clearAll")}
          </Button>
        </Group>
        <Text size="xs" c="dimmed">
          {t("javlibrarySync.history.clearHint")}
        </Text>
        {groups.length === 0 && (
          <Text size="sm" c="dimmed">
            {t("javlibrarySync.history.empty")}
          </Text>
        )}
        {groups.map((entry) => (
          <Stack key={entry.key} gap={2}>
            <Group gap="xs" wrap="wrap">
              <Checkbox
                size="xs"
                aria-label={t("javlibrarySync.history.selectGroup", { key: heading(entry) })}
                checked={selected.has(entry.key)}
                onChange={() => toggle(entry.key)}
              />
              <Text size="sm" fw={500}>
                {heading(entry)}
              </Text>
              <Text size="xs" c="dimmed">
                {t("javlibrarySync.history.groupCount", { count: entry.items.length })}
              </Text>
            </Group>
            {entry.items.slice(0, 50).map((item) => (
              <Group key={item.id} gap="xs" wrap="wrap" pl="lg">
                <Text size="xs">{item.number}</Text>
                <Text size="xs" c="dimmed">
                  {t(`javlibrarySync.diffs.category.${item.category}`)}
                  {" · "}
                  {t(`javlibrarySync.diffs.action.${item.action}`)}
                </Text>
                {/* (fork) 取消没赶上、账号上已经改了的要显眼 */}
                <Badge
                  size="xs"
                  variant={item.error === "cancel_too_late" ? "filled" : "light"}
                  color={badgeColor(item)}
                >
                  {t(`javlibrarySync.history.status.${item.status}` as never)}
                </Badge>
                {item.error && (
                  <Text size="xs" c="dimmed">
                    {errorText(item.error)}
                  </Text>
                )}
              </Group>
            ))}
          </Stack>
        ))}
        <ListPagination
          totalPages={data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : page}
          page={page}
          onChange={(next) => {
            setPage(next);
            setSelected(new Set());
          }}
        />
      </Stack>
    </FormModal>
  );
}
