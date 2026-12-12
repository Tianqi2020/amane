import { Button, Group, Loader, Modal, Stack, Table, Tabs, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLanguage } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getTaskOptions,
  listTasksOptions,
  listTasksQueryKey,
  listUnmappedFacetsOptions,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import { FacetNamesSyncCounts } from "@/components/task/task-result-panel";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

type NameKind = "studio" | "publisher";

function SyncTab() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const latest = useQuery({
    ...listTasksOptions({ query: { type: ["facet_names_sync"], limit: 1 } }),
    refetchInterval: 3_000,
  });
  const lastDone = useQuery({
    ...listTasksOptions({ query: { type: ["facet_names_sync"], status: ["done"], limit: 1 } }),
    refetchInterval: 3_000,
  });
  const doneId = lastDone.data?.items[0]?.id;
  const detail = useQuery({
    ...getTaskOptions({ path: { task_id: doneId ?? 0 } }),
    enabled: doneId != null,
  });
  const submit = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("facetNames.submitted") });
      void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const latestTask = latest.data?.items[0];
  const running = latestTask?.status === "queued" || latestTask?.status === "running";
  const result = detail.data?.result;
  const run = async () => {
    const ok = await confirm({
      title: t("facetNames.runTitle"),
      message: t("facetNames.runBody"),
      confirmLabel: t("facetNames.run"),
    });
    if (ok) submit.mutate({ body: { type: "facet_names_sync", dry_run: false } });
  };
  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {t("facetNames.syncIntro")}
      </Text>
      <Group>
        <Button
          variant="default"
          size="xs"
          loading={submit.isPending}
          disabled={running}
          onClick={() => submit.mutate({ body: { type: "facet_names_sync", dry_run: true } })}
        >
          {t("facetNames.preview")}
        </Button>
        <Button size="xs" disabled={running || submit.isPending} onClick={() => void run()}>
          {t("facetNames.run")}
        </Button>
        {running && (
          <Group gap={6}>
            <Loader size="xs" />
            <Text size="xs" c="dimmed">
              {t("facetNames.running")}
            </Text>
          </Group>
        )}
      </Group>
      <Text size="sm" fw={500}>
        {t("facetNames.last")}
      </Text>
      {result?.type === "facet_names_sync" ? (
        <FacetNamesSyncCounts result={result} />
      ) : (
        <Text size="sm" c="dimmed">
          {t("facetNames.none")}
        </Text>
      )}
    </Stack>
  );
}

function UnmappedTab({ kind }: { kind: NameKind }) {
  const { t } = useTranslation("metadata");
  const query = useQuery(listUnmappedFacetsOptions({ path: { kind } }));
  if (query.isPending) return <Loader size="sm" />;
  const data = query.data;
  if (!data?.available) {
    return (
      <Text size="sm" c="dimmed">
        {t("facetNames.unavailable")}
      </Text>
    );
  }
  if (data.items.length === 0) {
    return (
      <Text size="sm" c="dimmed">
        {t("facetNames.unmappedEmpty")}
      </Text>
    );
  }
  return (
    <Stack gap="xs">
      <Text size="sm" c="dimmed">
        {t("facetNames.unmappedIntro", { total: data.total })}
      </Text>
      <Table.ScrollContainer minWidth={420} mah={420}>
        <Table striped withTableBorder stickyHeader>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>{t("facetNames.name")}</Table.Th>
              <Table.Th>{t("facetNames.films")}</Table.Th>
              <Table.Th>{t("facetNames.reason")}</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {data.items.map((item) => (
              <Table.Tr key={item.name}>
                <Table.Td>{item.name}</Table.Td>
                <Table.Td>{item.count}</Table.Td>
                <Table.Td>{t(`facetNames.reasons.${item.reason}`)}</Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </Stack>
  );
}

/** 片商 / 厂牌显示名: 按 r18dev 的牌子统一名字 (先预览再执行), 并列出认不出来或对应不唯一的名字. */
export function FacetNamesButton({ kind }: { kind: NameKind }) {
  const { t } = useTranslation("metadata");
  const [opened, setOpened] = useState(false);
  return (
    <>
      <Button
        variant="default"
        leftSection={<IconLanguage size={16} />}
        onClick={() => setOpened(true)}
      >
        {t("facetNames.open")}
      </Button>
      <Modal
        opened={opened}
        onClose={() => setOpened(false)}
        title={t("facetNames.title")}
        size="xl"
        centered
      >
        <Stack gap="sm">
          <Tabs defaultValue="sync" keepMounted={false}>
            <Tabs.List>
              <Tabs.Tab value="sync">{t("facetNames.tabs.sync")}</Tabs.Tab>
              <Tabs.Tab value="unmapped">{t("facetNames.tabs.unmapped")}</Tabs.Tab>
            </Tabs.List>
            <Tabs.Panel value="sync" pt="sm">
              <SyncTab />
            </Tabs.Panel>
            <Tabs.Panel value="unmapped" pt="sm">
              <UnmappedTab kind={kind} />
            </Tabs.Panel>
          </Tabs>
        </Stack>
      </Modal>
    </>
  );
}
