import { Button, Group, Loader, Modal, Select, Stack, Table, Tabs, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLanguage } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  clearNameRevertMutation,
  getTaskOptions,
  listFilmRulesOptions,
  listNameRevertsOptions,
  listNameRevertsQueryKey,
  listTasksOptions,
  listTasksQueryKey,
  listUnmappedFacetsOptions,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type { FilmRuleSortField, UnmappedFacetName } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { SettingsLink } from "@/components/common/settings-link";
import { SortableTh } from "@/components/common/sortable-th";
import { FacetNamesSyncCounts } from "@/components/task/task-result-panel";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";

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
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listLockedPending" }] });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listUnmappedFacets" }] });
    }
    wasRunning.current = running;
  }, [running, queryClient]);
  const result = detail.data?.result;
  // 最近一次结束的任务可能是撤回 (含撤回预演): 同步页只认同步的结果, 撤回的不在这里显示、也不能当同步预演.
  const syncResult = result?.type === "facet_names_sync" && !result.revert ? result : undefined;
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
        filmRules: sum((p) => p.film_rules),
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

/** 撤回一次同步: 选任务 → 预览 → 执行; 下面列出撤销过的标记, 可以清掉 (清掉后同步才会重新处理这些牌子). */
function RevertTab() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const [picked, setPicked] = useState<string | null>(null);
  const syncs = useQuery({
    ...listTasksOptions({
      query: { type: ["facet_names_sync"], status: ["done", "failed"], limit: 30 },
    }),
    refetchInterval: 5_000,
  });
  // 列表里看不到任务的参数, 预演的任务也会出现; 选到不能撤回的任务时后端会拒绝并说明原因.
  const options = (syncs.data?.items ?? []).map((task) => ({
    value: String(task.id),
    label: t("facetNames.revert.taskLabel", {
      id: task.id,
      time: task.created_at ? new Date(task.created_at).toLocaleString() : "",
    }),
  }));
  const selected = picked ?? options[0]?.value ?? null;
  const active = useQuery({
    ...listTasksOptions({ query: { type: ["facet_names_sync"], limit: 1 } }),
    refetchInterval: 3_000,
  });
  const activeTask = active.data?.items[0];
  const running = activeTask?.status === "queued" || activeTask?.status === "running";
  const finishedId = syncs.data?.items[0]?.id;
  const detail = useQuery({
    ...getTaskOptions({ path: { task_id: finishedId ?? 0 } }),
    enabled: finishedId != null,
    refetchInterval: running ? 3_000 : false,
  });
  const result = detail.data?.result;
  const revertResult = result?.type === "facet_names_sync" ? result : undefined;
  // 最近一次结束的任务是对所选同步的预演 (没出错) 才能执行.
  const preview =
    revertResult?.dry_run && revertResult.revert?.task_id === Number(selected)
      ? revertResult.revert
      : undefined;
  const markers = useQuery(listNameRevertsOptions());
  const refreshAll = () => {
    void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
    void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
    void queryClient.invalidateQueries({ queryKey: [{ _id: "listLockedPending" }] });
    void queryClient.invalidateQueries({ queryKey: listNameRevertsQueryKey() });
  };
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) {
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listLockedPending" }] });
      void queryClient.invalidateQueries({ queryKey: listNameRevertsQueryKey() });
    }
    wasRunning.current = running;
  }, [running, queryClient]);
  const submit = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("facetNames.revert.submitted") });
      refreshAll();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const clear = useMutation({
    ...clearNameRevertMutation(),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("facetNames.revert.cleared") });
      refreshAll();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const revertBody = (dryRun: boolean) => ({
    type: "facet_names_sync" as const,
    dry_run: dryRun,
    revert_task_id: Number(selected),
  });
  const run = async () => {
    if (!preview) return;
    const parts = [preview.studio, preview.publisher].flatMap((part) => (part ? [part] : []));
    const ok = await confirm({
      title: t("facetNames.revert.runTitle"),
      message:
        t("facetNames.revert.runBody", {
          id: preview.task_id,
          films: parts.reduce((total, part) => total + (part.films_restored ?? 0), 0),
          deleted: parts.reduce((total, part) => total + (part.rules_deleted ?? []).length, 0),
          restored: parts.reduce((total, part) => total + (part.rules_restored ?? []).length, 0),
          recreated: parts.reduce((total, part) => total + (part.rules_recreated ?? []).length, 0),
          marked: parts.reduce((total, part) => total + (part.marked_names ?? 0), 0),
          filmRules: parts.reduce(
            (total, part) =>
              total +
              (part.film_rules_removed ?? 0) +
              (part.film_rules_restored ?? 0) +
              (part.film_rules_recovered ?? 0),
            0,
          ),
        }) +
        (parts.some((part) => part.rules_recorded === false)
          ? ` ${t("facetNames.revert.runBodyNoRules")}`
          : ""),
      confirmLabel: t("facetNames.revert.run"),
    });
    if (ok) submit.mutate({ body: revertBody(false) });
  };
  const clearMarker = async (id: number) => {
    const ok = await confirm({
      title: t("facetNames.revert.clearTitle"),
      message: t("facetNames.revert.clearBody"),
      confirmLabel: t("facetNames.revert.clear"),
    });
    if (ok) clear.mutate({ path: { revert_id: id } });
  };
  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {t("facetNames.revert.intro")}
      </Text>
      {options.length === 0 ? (
        <Text size="sm" c="dimmed">
          {t("facetNames.revert.none")}
        </Text>
      ) : (
        <Group align="flex-end">
          <Select
            label={t("facetNames.revert.pick")}
            data={options}
            value={selected}
            onChange={setPicked}
            allowDeselect={false}
            w={320}
          />
          <Button
            variant="default"
            size="xs"
            loading={submit.isPending}
            disabled={running || selected == null}
            onClick={() => {
              setPicked(selected);
              submit.mutate({ body: revertBody(true) });
            }}
          >
            {t("facetNames.revert.preview")}
          </Button>
          <Button
            size="xs"
            color="red"
            disabled={running || submit.isPending || !preview}
            onClick={() => void run()}
          >
            {t("facetNames.revert.run")}
          </Button>
          {running && <Loader size="xs" />}
        </Group>
      )}
      {!preview && !running && options.length > 0 && (
        <Text size="xs" c="dimmed">
          {t("facetNames.revert.previewFirst")}
        </Text>
      )}
      {revertResult?.revert && <FacetNamesSyncCounts result={revertResult} />}
      <Text size="sm" fw={500}>
        {t("facetNames.revert.markers")}
      </Text>
      {(markers.data?.items ?? []).length === 0 ? (
        <Text size="sm" c="dimmed">
          {t("facetNames.revert.markersNone")}
        </Text>
      ) : (
        (markers.data?.items ?? []).map((marker) => (
          <Group key={marker.id} gap="sm">
            <Text size="sm">
              {t("facetNames.revert.markerItem", {
                id: marker.task_id ?? "-",
                kind: t(`facetNames.filmRules.${marker.kind}`, { defaultValue: marker.kind }),
                names: marker.name_count,
              })}
            </Text>
            <Text size="xs" c="dimmed">
              {marker.names_sample.slice(0, 6).join(" / ")}
            </Text>
            <Button
              size="compact-xs"
              variant="default"
              loading={clear.isPending}
              onClick={() => void clearMarker(marker.id)}
            >
              {t("facetNames.revert.clear")}
            </Button>
          </Group>
        ))
      )}
    </Stack>
  );
}

const FILM_RULES_PAGE = 50;
const FILM_RULE_SORT_FIELDS = [
  "kind",
  "number",
  "source",
  "target",
  "task",
  "time",
] as const satisfies readonly FilmRuleSortField[];

/** 逐片结论 (只读): 类型筛选 + 分页. */
function FilmRulesTab({ panelKind }: { panelKind: NameKind }) {
  const { t } = useTranslation("metadata");
  // 默认跟随面板当前类别 (从片商面板打开就先看片商); 面板换类别时整个组件按 key 重建.
  const [kind, setKind] = useState<string>(panelKind);
  const [page, setPage] = useState(0);
  // 弹窗里服务端分页的表: 排序状态在组件内, 同时交给接口; 改排序回第 1 页
  const sort = useLocalSort("facet.filmRules", FILM_RULE_SORT_FIELDS);
  const onSort = (field: (typeof FILM_RULE_SORT_FIELDS)[number]) => {
    sort.onSort(field);
    setPage(0);
  };
  const query = useQuery({
    ...listFilmRulesOptions({
      query: {
        kind: kind === "all" ? undefined : (kind as NameKind),
        offset: page * FILM_RULES_PAGE,
        limit: FILM_RULES_PAGE,
        sort: sort.sortBy,
        order: sort.order,
      },
    }),
    placeholderData: (previous) => previous,
  });
  const data = query.data;
  const pages = Math.max(1, Math.ceil((data?.total ?? 0) / FILM_RULES_PAGE));
  return (
    <Stack gap="xs">
      <Text size="sm" c="dimmed">
        {t("facetNames.filmRules.intro", { total: data?.total ?? 0 })}
      </Text>
      <Select
        label={t("facetNames.filmRules.kind")}
        data={[
          { value: "all", label: t("facetNames.filmRules.all") },
          { value: "studio", label: t("facetNames.filmRules.studio") },
          { value: "publisher", label: t("facetNames.filmRules.publisher") },
        ]}
        value={kind}
        onChange={(value) => {
          setKind(value ?? "all");
          setPage(0);
        }}
        allowDeselect={false}
        w={200}
      />
      {query.isPending ? (
        <Loader size="sm" />
      ) : query.isError && data === undefined ? (
        <QueryError error={query.error} onRetry={() => void query.refetch()} />
      ) : (data?.items ?? []).length === 0 ? (
        <Text size="sm" c="dimmed">
          {t("facetNames.filmRules.empty")}
        </Text>
      ) : (
        <Table.ScrollContainer minWidth={520} mah={420}>
          <Table striped withTableBorder stickyHeader>
            <Table.Thead>
              <Table.Tr>
                <SortableTh
                  field="kind"
                  label={t("facetNames.filmRules.kind")}
                  sortBy={sort.sortBy}
                  order={sort.order}
                  onSort={onSort}
                />
                <SortableTh
                  field="number"
                  label={t("facetNames.filmRules.number")}
                  sortBy={sort.sortBy}
                  order={sort.order}
                  onSort={onSort}
                />
                <SortableTh
                  field="source"
                  label={t("facetNames.filmRules.source")}
                  sortBy={sort.sortBy}
                  order={sort.order}
                  onSort={onSort}
                />
                <SortableTh
                  field="target"
                  label={t("facetNames.filmRules.target")}
                  sortBy={sort.sortBy}
                  order={sort.order}
                  onSort={onSort}
                />
                <SortableTh
                  field="task"
                  label={t("facetNames.filmRules.task")}
                  sortBy={sort.sortBy}
                  order={sort.order}
                  onSort={onSort}
                />
                <SortableTh
                  field="time"
                  label={t("facetNames.filmRules.time")}
                  sortBy={sort.sortBy}
                  order={sort.order}
                  onSort={onSort}
                />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {(data?.items ?? []).map((item) => (
                <Table.Tr key={item.id}>
                  <Table.Td>
                    {item.kind === "studio"
                      ? t("facetNames.filmRules.studio")
                      : t("facetNames.filmRules.publisher")}
                  </Table.Td>
                  <Table.Td>{item.number ?? "-"}</Table.Td>
                  <Table.Td>{item.source_name}</Table.Td>
                  <Table.Td>{item.target_name}</Table.Td>
                  <Table.Td>{item.task_id ?? "-"}</Table.Td>
                  <Table.Td>{new Date(item.created_at).toLocaleString()}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      <Group gap="xs">
        <Button
          size="compact-xs"
          variant="default"
          disabled={page === 0}
          onClick={() => setPage(page - 1)}
        >
          {t("facetNames.filmRules.prev")}
        </Button>
        <Text size="xs" c="dimmed">
          {page + 1} / {pages}
        </Text>
        <Button
          size="compact-xs"
          variant="default"
          disabled={page + 1 >= pages}
          onClick={() => setPage(page + 1)}
        >
          {t("facetNames.filmRules.next")}
        </Button>
      </Group>
    </Stack>
  );
}

const UNMAPPED_SORT_KEYS = ["name", "films", "reason"] as const;
type UnmappedSortKey = (typeof UNMAPPED_SORT_KEYS)[number];

function UnmappedTab({ kind }: { kind: NameKind }) {
  const { t } = useTranslation("metadata");
  const query = useQuery(listUnmappedFacetsOptions({ path: { kind } }));
  // 清单一次取全 (弹窗里的小表): 前端排序, 状态不进地址
  const sort = useLocalSort("facet.unmapped", UNMAPPED_SORT_KEYS);
  // 原因列按显示出来的文字排, 不按内部代码
  const accessors = useMemo<SortAccessors<UnmappedFacetName, UnmappedSortKey>>(
    () => ({
      name: (item) => item.name,
      films: (item) => item.count,
      reason: (item) => t(`facetNames.reasons.${item.reason}`),
    }),
    [t],
  );
  const items = useSortedRows(query.data?.items ?? [], accessors, sort.sortBy, sort.order);
  if (query.isPending) return <Loader size="sm" />;
  const data = query.data;
  if (query.isError && !data) {
    return <QueryError error={query.error} onRetry={() => void query.refetch()} />;
  }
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
              <SortableTh
                field="name"
                label={t("facetNames.name")}
                sortBy={sort.sortBy}
                order={sort.order}
                onSort={sort.onSort}
              />
              <SortableTh
                field="films"
                label={t("facetNames.films")}
                sortBy={sort.sortBy}
                order={sort.order}
                onSort={sort.onSort}
              />
              <SortableTh
                field="reason"
                label={t("facetNames.reason")}
                sortBy={sort.sortBy}
                order={sort.order}
                onSort={sort.onSort}
              />
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {items.map((item) => (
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
  const { t } = useTranslation(["metadata", "common"]);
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
              <Tabs.Tab value="filmRules">{t("facetNames.tabs.filmRules")}</Tabs.Tab>
              <Tabs.Tab value="revert">{t("facetNames.tabs.revert")}</Tabs.Tab>
            </Tabs.List>
            <Tabs.Panel value="sync" pt="sm">
              <SyncTab />
            </Tabs.Panel>
            <Tabs.Panel value="unmapped" pt="sm">
              <UnmappedTab kind={kind} />
            </Tabs.Panel>
            <Tabs.Panel value="filmRules" pt="sm">
              <FilmRulesTab key={kind} panelKind={kind} />
            </Tabs.Panel>
            <Tabs.Panel value="revert" pt="sm">
              <RevertTab />
            </Tabs.Panel>
          </Tabs>
          {/* (fork) 同步选项在设置的「片商 / 厂牌名」页; 入口放在弹窗里, 页面上不另摆齿轮. */}
          <Group>
            <SettingsLink
              section="facet_names"
              variant="text"
              label={t("common:settingsLink.namesSettings")}
            />
          </Group>
        </Stack>
      </Modal>
    </>
  );
}
