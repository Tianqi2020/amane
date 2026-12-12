import { Button, Group, Loader, Modal, Stack, Table, Tabs, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLanguage } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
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
  // 失败的任务 (备份失败、拒绝执行、有改名被拒绝) 也带结果, 取最近一次结束的.
  const lastFinished = useQuery({
    ...listTasksOptions({
      query: { type: ["facet_names_sync"], status: ["done", "failed"], limit: 1 },
    }),
    refetchInterval: 3_000,
  });
  const finishedId = lastFinished.data?.items[0]?.id;
  const detail = useQuery({
    ...getTaskOptions({ path: { task_id: finishedId ?? 0 } }),
    enabled: finishedId != null,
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
  // 跑完后分类列表与未映射清单都要重新拉取.
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) {
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listUnmappedFacets" }] });
    }
    wasRunning.current = running;
  }, [running, queryClient]);
  const result = detail.data?.result;
  const syncResult = result?.type === "facet_names_sync" ? result : undefined;
  // 本轮的预演: 最近一次结束的任务是预演, 且没被拒绝 (执行过之后要重新预演).
  const preview =
    syncResult?.dry_run && !syncResult.skipped && (syncResult.refused ?? []).length === 0
      ? syncResult
      : undefined;
  const run = async () => {
    if (!preview) return;
    const parts = [preview.studio, preview.publisher].flatMap((part) => (part ? [part] : []));
    const sum = (pick: (part: (typeof parts)[number]) => number | undefined) =>
      parts.reduce((total, part) => total + (pick(part) ?? 0), 0);
    const ok = await confirm({
      title: t("facetNames.runTitle"),
      message: t("facetNames.runBody", {
        added: sum((p) => p.rules_added),
        changed: sum((p) => p.rules_changed),
        removed: sum((p) => p.rules_removed),
        renamed: sum((p) => p.entities_renamed),
        merged: sum((p) => p.entities_merged),
        byFilm: sum((p) => p.by_film_rules),
        filmChanges: sum((p) => p.film_changes),
        films: sum((p) => p.films_changed),
      }),
      confirmLabel: t("facetNames.run"),
    });
    if (ok)
      submit.mutate({ body: { type: "facet_names_sync", dry_run: false, confirm_all: true } });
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
        <Button
          size="xs"
          disabled={running || submit.isPending || !preview}
          onClick={() => void run()}
        >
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
      {!preview && !running && (
        <Text size="xs" c="dimmed">
          {t("facetNames.previewFirst")}
        </Text>
      )}
      <Text size="sm" fw={500}>
        {t("facetNames.last")}
      </Text>
      {syncResult ? (
        <FacetNamesSyncCounts result={syncResult} />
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
                <Table.Td>
                  <Text size="sm">{t(`facetNames.reasons.${item.reason}`)}</Text>
                  {item.by_film && (
                    <Text size="xs" c="dimmed">
                      {t("facetNames.byFilm", {
                        films: item.by_film.films,
                        resolved: item.by_film.resolved,
                        notInR18: item.by_film.not_in_r18,
                        noBrand: item.by_film.no_brand,
                      })}
                      {item.by_film.brands.map((brand) => (
                        <span key={brand.ids.join(",")}>
                          {" · "}
                          {t("facetNames.byFilmBrand", {
                            name: brand.name,
                            films: brand.films,
                            skipped: brand.usable ? "" : t("facetNames.byFilmSkipped"),
                          })}
                        </span>
                      ))}
                      {item.by_film.name_brands > 1 && (
                        <span>
                          {" · "}
                          {t("facetNames.nameBrands", { brands: item.by_film.name_brands })}
                        </span>
                      )}
                    </Text>
                  )}
                </Table.Td>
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
