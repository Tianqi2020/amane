// (fork) 「锁住未改」: 用户锁住而统一写法没改的影片, 确认后强行改 (要求清单 A-18).
import { Anchor, Button, Checkbox, Table, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLock } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  applyLockedPendingMutation,
  listLockedPendingOptions,
} from "@/client/@tanstack/react-query.gen";
import { applyLockedPending } from "@/client/sdk.gen";
import type { FacetKind } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";
import { useUndoToast, withUndoBatch } from "@/lib/undo-toast";

/** 没有这样的影片时整个不显示. */
export function LockedFacetButton({ kind }: { kind: FacetKind }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const showUndo = useUndoToast();
  const [opened, setOpened] = useState(false);
  // 默认全选: 记取消勾选的.
  const [unchecked, setUnchecked] = useState<ReadonlySet<number>>(new Set());
  const { data } = useQuery({
    ...listLockedPendingOptions({ path: { kind } }),
    // 后端对锁住的片现算, 不定时刷: 进页面、窗口聚焦和分类操作之后刷.
    staleTime: 0,
    refetchOnWindowFocus: true,
  });
  const items = data?.items ?? [];
  const chosen = items.filter((item) => !unchecked.has(item.metadata_id));
  const apply = useMutation({
    ...applyLockedPendingMutation(),
    mutationFn: (options: Parameters<typeof applyLockedPending>[0]) =>
      withUndoBatch(applyLockedPending({ ...options, throwOnError: true })),
    onSuccess: (res) => {
      showUndo(
        t("lockedPending.done", { changed: res.changed, skipped: res.skipped }),
        "teal",
        res.undoBatch,
      );
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listLockedPending" }] });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
      setUnchecked(new Set());
      setOpened(false);
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  if (items.length === 0) return null;

  const toggle = (id: number) =>
    setUnchecked((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const submit = () =>
    apply.mutate({
      path: { kind },
      body: {
        items: chosen.map(({ metadata_id, before, after }) => ({ metadata_id, before, after })),
      },
    });

  return (
    <>
      <Button
        variant="default"
        leftSection={<IconLock size={16} />}
        onClick={() => setOpened(true)}
      >
        {t("lockedPending.open", { total: items.length })}
      </Button>
      <FormModal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("lockedPending.title")}
        onSubmit={submit}
        submitting={apply.isPending}
        submitDisabled={chosen.length === 0}
        submitLabel={t("lockedPending.apply", { total: chosen.length })}
        submitColor="red"
      >
        <Text size="sm" c="dimmed">
          {t("lockedPending.intro")}
        </Text>
        <Table.ScrollContainer minWidth={520} mah={420}>
          <Table striped withTableBorder stickyHeader>
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={40}>
                  <Checkbox
                    aria-label={t("lockedPending.all")}
                    checked={chosen.length === items.length}
                    indeterminate={chosen.length > 0 && chosen.length < items.length}
                    onChange={() =>
                      setUnchecked(
                        chosen.length === items.length
                          ? new Set(items.map((item) => item.metadata_id))
                          : new Set(),
                      )
                    }
                  />
                </Table.Th>
                <Table.Th>{t("lockedPending.number")}</Table.Th>
                <Table.Th>{t("lockedPending.before")}</Table.Th>
                <Table.Th>{t("lockedPending.after")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={item.metadata_id}>
                  <Table.Td>
                    <Checkbox
                      aria-label={item.number}
                      checked={!unchecked.has(item.metadata_id)}
                      onChange={() => toggle(item.metadata_id)}
                    />
                  </Table.Td>
                  <Table.Td>
                    <Anchor
                      size="sm"
                      renderRoot={(props) => (
                        <Link
                          {...props}
                          to="/meta/$metadataId"
                          params={{ metadataId: String(item.metadata_id) }}
                        />
                      )}
                    >
                      {item.number}
                    </Anchor>
                  </Table.Td>
                  <Table.Td>{item.before.join(" / ")}</Table.Td>
                  <Table.Td>{item.after.join(" / ") || t("lockedPending.removed")}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      </FormModal>
    </>
  );
}
