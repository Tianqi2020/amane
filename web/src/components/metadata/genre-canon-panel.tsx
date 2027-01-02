import {
  Badge,
  Button,
  Center,
  Group,
  Loader,
  Select,
  Stack,
  Table,
  Tabs,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconCheck, IconPencil, IconRestore, IconSearch, IconX } from "@tabler/icons-react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useVisitText } from "@/lib/ui-prefs";
import { useTranslation } from "react-i18next";
import {
  getTaskOptions,
  listGenreChangesOptions,
  listGenreChangesQueryKey,
  revertGenreChangeMutation,
  listGenreReviewsOptions,
  listGenresOptions,
  listTasksOptions,
  listTasksQueryKey,
  resetGenreNameMutation,
  setGenreMappingMutation,
  setGenreNameMutation,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type { GenreItem, GenreReviewItem } from "@/client/types.gen";
import { GenreCanonicalizeCounts } from "@/components/task/task-result-panel";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { EmptyState } from "@/components/common/empty-state";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { QueryError } from "@/components/common/query-error";
import { ListPagination } from "@/components/common/list-pagination";
import { SortableTh } from "@/components/common/sortable-th";
import { useLocalSort, useSortedRows, type SortAccessors } from "@/lib/table-sort";

const PAGE_SIZE = 20;

// (fork) 两张表接口一次取全, 前端排序 (类别表的分页在排序、搜索之后切).
const REVIEW_SORT_FIELDS = ["tag", "films", "suggest"] as const;
type ReviewSortField = (typeof REVIEW_SORT_FIELDS)[number];
const REVIEW_ACCESSORS: SortAccessors<GenreReviewItem, ReviewSortField> = {
  tag: (item) => item.source_name,
  films: (item) => item.film_count,
  suggest: (item) => item.suggested_name,
};
const CATALOG_SORT_FIELDS = ["ja", "zh_cn", "zh_tw"] as const;
type CatalogSortField = (typeof CATALOG_SORT_FIELDS)[number];
const CATALOG_ACCESSORS: SortAccessors<GenreItem, CatalogSortField> = {
  ja: (item) => item.ja,
  zh_cn: (item) => item.zh_cn,
  zh_tw: (item) => item.zh_tw,
};

function useErrorToast() {
  const { t } = useTranslation("common");
  return (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("toast.operationFailed")),
      color: "red",
    });
}

/** 收敛: 先预览再执行, 并展示最近一次的结果. */
function ConvergeTab() {
  const { t } = useTranslation("metadata");
  const queryClient = useQueryClient();
  const onError = useErrorToast();
  const latest = useQuery({
    ...listTasksOptions({ query: { type: ["genre_canonicalize"], limit: 1 } }),
    refetchInterval: 3_000,
  });
  const lastDone = useQuery({
    ...listTasksOptions({
      query: { type: ["genre_canonicalize"], status: ["done"], limit: 1 },
    }),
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
      notifications.show({
        color: "blue",
        message: t("genreCanon.converge.submitted"),
      });
      void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
    },
    onError,
  });
  const latestTask = latest.data?.items[0];
  const running = latestTask?.status === "queued" || latestTask?.status === "running";
  const result = detail.data?.result;
  const run = async () => {
    const ok = await confirm({
      title: t("genreCanon.converge.runTitle"),
      message: t("genreCanon.converge.runBody"),
      confirmLabel: t("genreCanon.converge.run"),
    });
    if (ok)
      submit.mutate({
        body: { type: "genre_canonicalize", dry_run: false, confirm_all: true },
      });
  };
  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {t("genreCanon.converge.intro")}
      </Text>
      <Group>
        <Button
          variant="default"
          size="xs"
          loading={submit.isPending}
          disabled={running}
          onClick={() =>
            submit.mutate({
              body: { type: "genre_canonicalize", dry_run: true },
            })
          }
        >
          {t("genreCanon.converge.preview")}
        </Button>
        <Button size="xs" disabled={running || submit.isPending} onClick={() => void run()}>
          {t("genreCanon.converge.run")}
        </Button>
        {running && (
          <Group gap={6}>
            <Loader size="xs" />
            <Text size="xs" c="dimmed">
              {t("genreCanon.converge.running")}
            </Text>
          </Group>
        )}
      </Group>
      <Text size="sm" fw={500}>
        {t("genreCanon.converge.last")}
      </Text>
      {result?.type === "genre_canonicalize" ? (
        <GenreCanonicalizeCounts result={result} />
      ) : (
        <Text size="sm" c="dimmed">
          {t("genreCanon.converge.none")}
        </Text>
      )}
    </Stack>
  );
}

const KEEP = "keep";
const ATTR = "attr";
const MAP_PREFIX = "map:";

function ReviewRow({
  item,
  options,
}: {
  item: GenreReviewItem;
  options: { value: string; label: string }[];
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const onError = useErrorToast();
  const [choice, setChoice] = useState<string | null>(
    item.suggested_code ? `${MAP_PREFIX}${item.suggested_code}` : null,
  );
  const submit = useMutation({ ...submitTaskMutation(), onError });
  const decide = useMutation({
    ...setGenreMappingMutation(),
    onSuccess: () => {
      // 判定写成手动行后, 对挂这个标签的影片重算并写库 (NFO 按设置跟上).
      submit.mutate({
        body: {
          type: "genre_canonicalize",
          tags: [item.source_name],
          use_llm: false,
        },
      });
      notifications.show({
        color: "teal",
        message: t("genreCanon.review.applied"),
      });
      void queryClient.invalidateQueries({
        queryKey: listGenreReviewsOptions().queryKey,
      });
      void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
    },
    onError,
  });
  const apply = () => {
    if (choice == null) return;
    const body =
      choice === KEEP
        ? { source_name: item.source_name, action: "keep" as const }
        : choice === ATTR
          ? { source_name: item.source_name, action: "attr" as const }
          : {
              source_name: item.source_name,
              action: "map" as const,
              code: choice.slice(MAP_PREFIX.length),
            };
    decide.mutate({ body });
  };
  return (
    <Table.Tr>
      <Table.Td>
        <Stack gap={0}>
          <Text size="sm">{item.source_name}</Text>
          {(item.raw_names ?? []).length > 0 && (
            <Text size="xs" c="dimmed">
              {(item.raw_names ?? []).join(" / ")}
            </Text>
          )}
        </Stack>
      </Table.Td>
      <Table.Td>{item.film_count}</Table.Td>
      <Table.Td>
        <Stack gap={0}>
          <Text size="xs">{item.suggested_name ?? "-"}</Text>
          <Text size="xs" c="dimmed" lineClamp={2}>
            {item.reason}
          </Text>
        </Stack>
      </Table.Td>
      <Table.Td w={220}>
        <Select
          size="xs"
          searchable
          clearable={false}
          data={options}
          value={choice}
          onChange={setChoice}
          placeholder={t("genreCanon.review.pickPlaceholder")}
        />
      </Table.Td>
      <Table.Td>
        <Button
          size="xs"
          variant="light"
          disabled={choice == null}
          loading={decide.isPending || submit.isPending}
          onClick={apply}
        >
          {t("genreCanon.review.apply")}
        </Button>
      </Table.Td>
    </Table.Tr>
  );
}

function ReviewTab() {
  const { t } = useTranslation("metadata");
  const reviews = useQuery({
    ...listGenreReviewsOptions(),
    placeholderData: keepPreviousData,
  });
  const genres = useQuery(listGenresOptions());
  const options = useMemo(() => {
    const base = [
      { value: KEEP, label: t("genreCanon.review.keep") },
      { value: ATTR, label: t("genreCanon.review.attr") },
    ];
    const mapped = (genres.data?.items ?? [])
      .filter((g) => g.kind === "content")
      .map((g) => ({
        value: `${MAP_PREFIX}${g.code}`,
        label: t("genreCanon.review.mapTo", { name: `${g.zh_cn} (${g.ja})` }),
      }));
    return [...base, ...mapped];
  }, [genres.data, t]);
  const rawItems = reviews.data?.items ?? [];
  const { sortBy, order, onSort } = useLocalSort("genre.review", REVIEW_SORT_FIELDS);
  const items = useSortedRows(rawItems, REVIEW_ACCESSORS, sortBy, order);
  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {t("genreCanon.review.intro")}
      </Text>
      {reviews.isError && (
        <QueryError error={reviews.error} onRetry={() => void reviews.refetch()} />
      )}
      <Table>
        <Table.Thead>
          <Table.Tr>
            <SortableTh
              field="tag"
              label={t("genreCanon.review.tag")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="films"
              label={t("genreCanon.review.films")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="suggest"
              label={t("genreCanon.review.suggest")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <Table.Th>{t("genreCanon.review.decision")}</Table.Th>
            <Table.Th />
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {items.map((item) => (
            <ReviewRow key={item.source_name} item={item} options={options} />
          ))}
        </Table.Tbody>
      </Table>
      {reviews.isSuccess && items.length === 0 && (
        <Text c="dimmed" size="sm" ta="center" py="md">
          {t("genreCanon.review.empty")}
        </Text>
      )}
    </Stack>
  );
}

function GenreRow({ item }: { item: GenreItem }) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const onError = useErrorToast();
  const [editing, setEditing] = useState(false);
  const [cn, setCn] = useState(item.zh_cn);
  const [tw, setTw] = useState(item.zh_tw);
  const done = (renamed: number, locked = 0) => {
    setEditing(false);
    if (locked > 0) {
      notifications.show({
        color: "yellow",
        message: t("genreCanon.catalog.lockedSkipped", { total: locked }),
      });
    }
    notifications.show({
      color: "teal",
      message:
        renamed > 0
          ? t("genreCanon.catalog.saved", { count: renamed })
          : t("genreCanon.catalog.savedNoRename"),
    });
    void queryClient.invalidateQueries({
      queryKey: listGenresOptions().queryKey,
    });
    void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
    void queryClient.invalidateQueries({ queryKey: [{ _id: "listLockedPending" }] });
  };
  const save = useMutation({
    ...setGenreNameMutation(),
    onSuccess: (res) => done(res.changed_metadata ?? 0, res.locked_skipped ?? 0),
    onError,
  });
  const reset = useMutation({
    ...resetGenreNameMutation(),
    onSuccess: (res) => done(res.changed_metadata ?? 0, res.locked_skipped ?? 0),
    onError,
  });
  const submit = () =>
    save.mutate({
      path: { code: item.code },
      // 与内置值相同的不当作覆盖.
      body: {
        zh_cn: cn.trim() === item.builtin_zh_cn ? null : cn.trim(),
        zh_tw: tw.trim() === item.builtin_zh_tw ? null : tw.trim(),
      },
    });
  const editable = item.kind === "content";
  return (
    <Table.Tr>
      <Table.Td>
        <Text size="xs">{item.ja}</Text>
        <Text size="xs" c="dimmed">
          {item.jl_zh}
        </Text>
      </Table.Td>
      <Table.Td>
        {editing ? (
          <TextInput size="xs" value={cn} onChange={(e) => setCn(e.currentTarget.value)} />
        ) : (
          item.zh_cn
        )}
      </Table.Td>
      <Table.Td>
        {editing ? (
          <TextInput size="xs" value={tw} onChange={(e) => setTw(e.currentTarget.value)} />
        ) : (
          item.zh_tw
        )}
      </Table.Td>
      <Table.Td>
        {!editable && (
          <Badge variant="light" color="gray">
            {t("genreCanon.catalog.attr")}
          </Badge>
        )}
        {item.overridden && (
          <Badge variant="light" color="blue">
            {t("genreCanon.catalog.edited")}
          </Badge>
        )}
      </Table.Td>
      <Table.Td>
        {editable &&
          (editing ? (
            <Group gap={4} wrap="nowrap">
              <HintedActionIcon
                label={t("common:actions.save")}
                variant="subtle"
                loading={save.isPending}
                disabled={cn.trim() === "" || tw.trim() === ""}
                onClick={submit}
              >
                <IconCheck size={16} />
              </HintedActionIcon>
              <HintedActionIcon
                label={t("common:actions.cancel")}
                variant="subtle"
                color="gray"
                onClick={() => setEditing(false)}
              >
                <IconX size={16} />
              </HintedActionIcon>
            </Group>
          ) : (
            <Group gap={4} wrap="nowrap">
              <HintedActionIcon
                label={t("common:actions.edit")}
                variant="subtle"
                onClick={() => {
                  setCn(item.zh_cn);
                  setTw(item.zh_tw);
                  setEditing(true);
                }}
              >
                <IconPencil size={16} />
              </HintedActionIcon>
              {item.overridden && (
                <HintedActionIcon
                  label={t("genreCanon.catalog.reset")}
                  variant="subtle"
                  color="gray"
                  loading={reset.isPending}
                  onClick={() => reset.mutate({ path: { code: item.code } })}
                >
                  <IconRestore size={16} />
                </HintedActionIcon>
              )}
            </Group>
          ))}
      </Table.Td>
    </Table.Tr>
  );
}

function CatalogTab() {
  const { t } = useTranslation("metadata");
  const [search, setSearch] = useVisitText("genre.canon.search"); // (fork) 搜索词刷新后还在, 离开后清空
  const [page, setPage] = useState(1);
  const genres = useQuery(listGenresOptions());
  const { sortBy, order, onSort: toggleSort } = useLocalSort("genre.catalog", CATALOG_SORT_FIELDS);
  const onSort = (field: CatalogSortField) => {
    toggleSort(field);
    setPage(1);
  };
  const sorted = useSortedRows(genres.data?.items ?? [], CATALOG_ACCESSORS, sortBy, order);
  const filtered = useMemo(() => {
    const needle = search.trim().toLowerCase();
    if (!needle) return sorted;
    return sorted.filter((g) =>
      [g.ja, g.jl_zh, g.zh_cn, g.zh_tw, g.en].some((name) => name.toLowerCase().includes(needle)),
    );
  }, [sorted, search]);
  const pageItems = filtered.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);
  return (
    <Stack gap="sm">
      <Text size="xs" c="dimmed">
        {t("genreCanon.catalog.note")}
      </Text>
      {genres.isError && <QueryError error={genres.error} onRetry={() => void genres.refetch()} />}
      {genres.isPending && <Loader size="sm" />}
      <TextInput
        value={search}
        onChange={(e) => {
          setSearch(e.currentTarget.value);
          setPage(1);
        }}
        placeholder={t("genreCanon.catalog.search")}
        leftSection={<IconSearch size={16} />}
      />
      <Table>
        <Table.Thead>
          <Table.Tr>
            <SortableTh
              field="ja"
              label={t("genreCanon.catalog.ja")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="zh_cn"
              label={t("genreCanon.catalog.zhCn")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <SortableTh
              field="zh_tw"
              label={t("genreCanon.catalog.zhTw")}
              sortBy={sortBy}
              order={order}
              onSort={onSort}
            />
            <Table.Th />
            <Table.Th />
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {pageItems.map((item) => (
            <GenreRow key={`${item.code}:${item.zh_cn}:${item.zh_tw}`} item={item} />
          ))}
        </Table.Tbody>
      </Table>
      <ListPagination
        totalPages={Math.ceil(filtered.length / PAGE_SIZE)}
        page={page}
        onChange={setPage}
      />
    </Stack>
  );
}

/** 分类映射、译名、显示名的改动记录 (含启动时改判的手工映射), 可撤销; 撤销映射时影片标签由后端当场还原. */
function ChangesTab() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const onError = useErrorToast();
  const changes = useQuery(listGenreChangesOptions());
  const genres = useQuery(listGenresOptions());
  const revert = useMutation({
    ...revertGenreChangeMutation(),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("genreCanon.changes.reverted") });
      // 「类别」「待审」两个页签读的也是这些映射与名称.
      void queryClient.invalidateQueries({ queryKey: listGenreChangesQueryKey() });
      void queryClient.invalidateQueries({ queryKey: listGenresOptions().queryKey });
      void queryClient.invalidateQueries({ queryKey: listGenreReviewsOptions().queryKey });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listLockedPending" }] });
    },
    onError,
  });
  // (fork) 刷新失败时手头的旧数据照常列出, 错误摆在上面.
  const failure = changes.error != null && (
    <QueryError
      error={changes.error}
      title={t("genreCanon.changes.loadError")}
      onRetry={() => void changes.refetch()}
    />
  );
  if (changes.data == null) {
    return (
      failure || (
        <Center py="xl">
          <Loader size="sm" />
        </Center>
      )
    );
  }
  if (changes.data.length === 0) {
    return failure || <EmptyState message={t("genreCanon.changes.empty")} />;
  }

  const category = (code: unknown) => {
    const found = genres.data?.items.find((g) => g.code === code);
    return found ? `${found.zh_cn} (${found.ja})` : String(code);
  };
  /** 改动前后: 用「待审」页签的叫法. */
  const shown = (log: string, row: Record<string, unknown> | null) => {
    if (row == null) {
      return log === "genre_name" ? t("genreCanon.changes.builtin") : t("genreCanon.changes.none");
    }
    if (log === "tag_translation") return String(row.translated);
    if (log === "genre_name") return [row.zh_cn, row.zh_tw].filter(Boolean).join(" / ");
    if (row.action === "map") return t("genreCanon.review.mapTo", { name: category(row.code) });
    if (row.action === "attr") return t("genreCanon.review.attr");
    if (row.action === "review") return t("genreCanon.changes.review");
    const keep = t("genreCanon.review.keep");
    return row.keep_name ? `${keep}: ${String(row.keep_name)}` : keep;
  };

  return (
    <Stack gap="sm">
      {failure}
      <Text size="xs" c="dimmed">
        {t("genreCanon.changes.limit")}
      </Text>
      <Table.ScrollContainer minWidth={560} type="native">
        <Table fz="xs">
          <Table.Thead>
            <Table.Tr>
              <Table.Th>{t("genreCanon.changes.time")}</Table.Th>
              <Table.Th>{t("genreCanon.changes.tag")}</Table.Th>
              <Table.Th>{t("genreCanon.changes.before")}</Table.Th>
              <Table.Th>{t("genreCanon.changes.after")}</Table.Th>
              <Table.Th />
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {changes.data.map((c) => (
              <Table.Tr key={c.id}>
                <Table.Td>{new Date(c.created_at).toLocaleString()}</Table.Td>
                {/* 改显示名的记录, 名称一栏存的是类别代码 */}
                <Table.Td>
                  {c.log === "genre_name" ? category(c.source_name) : c.source_name}
                </Table.Td>
                <Table.Td>{shown(c.log, c.before)}</Table.Td>
                <Table.Td>{shown(c.log, c.after)}</Table.Td>
                <Table.Td>
                  <Button
                    size="compact-xs"
                    variant="default"
                    leftSection={<IconRestore size={12} />}
                    style={{ flexShrink: 0 }}
                    loading={revert.isPending && revert.variables?.path.change_id === c.id}
                    onClick={() => revert.mutate({ path: { change_id: c.id } })}
                  >
                    {t("genreCanon.changes.revert")}
                  </Button>
                </Table.Td>
              </Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
    </Stack>
  );
}

/** 标签类别表 (标签管理的「类别」页签): 按 JavLibrary 类别表收敛标签 (先预览再执行), 待审映射的判定, 类别显示名的编辑. */
export function GenreCanonBody() {
  const { t } = useTranslation("metadata");
  return (
    <Stack gap="sm">
      <Text size="sm" c="dimmed">
        {t("genreCanon.intro")}
      </Text>
      <Tabs defaultValue="converge" variant="pills" keepMounted={false}>
        <Tabs.List>
          <Tabs.Tab value="converge">{t("genreCanon.tabs.converge")}</Tabs.Tab>
          <Tabs.Tab value="review">{t("genreCanon.tabs.review")}</Tabs.Tab>
          <Tabs.Tab value="catalog">{t("genreCanon.tabs.catalog")}</Tabs.Tab>
          <Tabs.Tab value="changes">{t("genreCanon.tabs.changes")}</Tabs.Tab>
        </Tabs.List>
        <Tabs.Panel value="converge" pt="sm">
          <ConvergeTab />
        </Tabs.Panel>
        <Tabs.Panel value="review" pt="sm">
          <ReviewTab />
        </Tabs.Panel>
        <Tabs.Panel value="catalog" pt="sm">
          <CatalogTab />
        </Tabs.Panel>
        <Tabs.Panel value="changes" pt="sm">
          <ChangesTab />
        </Tabs.Panel>
      </Tabs>
    </Stack>
  );
}
