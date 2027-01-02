import {
  Anchor,
  Badge,
  Button,
  Checkbox,
  Group,
  Radio,
  Stack,
  Table,
  Text,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  decideDiffsMutation,
  decisionHistoryQueryKey,
  javlibraryDiffsOptions,
  javlibraryDiffsQueryKey,
  javlibrarySyncStatusQueryKey,
  listTasksQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { javlibraryDiffsCsv } from "@/client/sdk.gen";
import type { DiffAction, DiffCategory, DiffItem, MarkFlags } from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { ListPagination } from "@/components/common/list-pagination";
import { HistoryModal } from "@/components/javlibrary-sync/history-modal";
import { DIFF_CATEGORIES, markKeys } from "@/components/javlibrary-sync/marks";
import { PendingSection } from "@/components/javlibrary-sync/pending-section";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";

const PAGE_SIZE = 50;

type Scope = "selected" | "category" | "all";
type CategoryFilter = DiffCategory | "all";

const rowKey = (item: DiffItem) => `${item.category}|${item.number}`;

/** 账号与本地的差异: 按类别看、逐条 / 整类 / 全部决定, 导出 CSV, 打开决定历史. 后端不会自动写账号. */
export function DiffSection() {
  const { t } = useTranslation(["settings", "common"]);
  const queryClient = useQueryClient();
  const [category, setCategory] = useState<CategoryFilter>("all");
  const [includeSkipped, setIncludeSkipped] = useState(false);
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<ReadonlyMap<string, DiffItem>>(new Map());
  const [scope, setScope] = useState<Scope>("selected");
  const [choosing, setChoosing] = useState(false);
  /** 三选一没有默认项: 必须自己选了才能确定. */
  const [choice, setChoice] = useState<DiffAction | null>(null);
  const [history, setHistory] = useState(false);

  const filter = category === "all" ? undefined : category;
  const diffs = useQuery(
    javlibraryDiffsOptions({
      query: {
        category: filter,
        include_skipped: includeSkipped,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      },
    }),
  );
  const data = diffs.data;
  const items = data?.items ?? [];

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: javlibraryDiffsQueryKey() });
    void queryClient.invalidateQueries({ queryKey: javlibrarySyncStatusQueryKey() });
    void queryClient.invalidateQueries({ queryKey: decisionHistoryQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
  };
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: toneColor("danger"),
    });
  const decide = useMutation({
    ...decideDiffsMutation(),
    onSuccess: (result) => {
      notifications.show({
        color: toneColor("progress"),
        message: t("javlibrarySync.diffs.done", {
          recorded: result.recorded,
          pending: result.pending,
        }),
      });
      if (result.not_applicable > 0) {
        notifications.show({
          color: toneColor("warning"),
          message: t("javlibrarySync.diffs.notApplicable", { count: result.not_applicable }),
        });
      }
      setSelected(new Map());
      setChoosing(false);
      refresh();
    },
    onError: (err) => {
      onError(err);
      // 409: 清单变了, 重取让用户看新的.
      refresh();
    },
  });
  const exportCsv = useMutation({
    mutationFn: async () => {
      const { data: blob } = await javlibraryDiffsCsv({
        query: { category: filter, include_skipped: includeSkipped },
        parseAs: "blob",
        throwOnError: true,
      });
      if (!(blob instanceof Blob)) return;
      const link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = "javlibrary-diffs.csv";
      link.click();
      URL.revokeObjectURL(link.href);
    },
    onError,
  });

  const changeCategory = (next: CategoryFilter) => {
    setCategory(next);
    setPage(1);
    setSelected(new Map());
    setScope("selected");
  };
  const toggle = (item: DiffItem) => {
    const next = new Map(selected);
    if (!next.delete(rowKey(item))) next.set(rowKey(item), item);
    setSelected(next);
  };
  /** 忽略过的行不能再选: 在决定历史里清除后会重新列出. */
  const selectable = items.filter((item) => !item.skipped);
  const allOnPage = selectable.length > 0 && selectable.every((item) => selected.has(rowKey(item)));
  const togglePage = () => {
    const next = new Map(selected);
    for (const item of selectable) {
      if (allOnPage) next.delete(rowKey(item));
      else next.set(rowKey(item), item);
    }
    setSelected(next);
  };

  /** 当前作用范围里涉及的类别: 决定哪些按钮可用. */
  const targets: DiffCategory[] =
    scope === "selected"
      ? [...new Set([...selected.values()].map((item) => item.category))]
      : scope === "category" && filter !== undefined
        ? [filter]
        : DIFF_CATEGORIES.filter((name) => (data?.counts[name] ?? 0) > 0);
  const some = (names: DiffCategory[]) => targets.some((name) => names.includes(name));
  const busy = decide.isPending;
  /** ``only``: 只作用于这一类. 不给时, 「同步到账号」不带上账号独有的拥有 (要走三选一). */
  const submit = (action: DiffAction, only?: DiffCategory) => {
    if (scope === "selected") {
      const chosen = [...selected.values()].filter((item) =>
        only !== undefined
          ? item.category === only
          : !(action === "to_cloud" && item.category === "owned_cloud_only"),
      );
      decide.mutate({
        body: {
          action,
          items: chosen.map((item) => ({ number: item.number, category: item.category })),
        },
      });
      return;
    }
    const whole = only ?? (scope === "category" ? filter : undefined);
    // 带上看到的那份清单版本: 之后清单变了后端回 409, 不动没看过的.
    const seen = data?.snapshots[whole ?? "all"];
    decide.mutate({
      body: { action, seen, ...(whole !== undefined ? { category: whole } : { all: true }) },
    });
  };
  /** 当前作用范围里这一类会被批量决定作用到几条. */
  const countOf = (name: DiffCategory) => {
    // 来自 Emby 的「看过」清不掉, 不能算进「清掉」的条数.
    const clearing = name === "watched_local_only";
    if (scope === "selected") {
      return [...selected.values()].filter(
        (item) => item.category === name && (!clearing || item.actions.includes("to_local")),
      ).length;
    }
    if (scope === "category" && filter !== name) return 0;
    return (clearing ? data?.clearable_watched : data?.actionable[name]) ?? 0;
  };
  /** 提交前列出会改什么, 用户确认后才提交. */
  const confirmed = (title: string, lines: string[], note?: string) =>
    confirm({
      title,
      message: (
        <Stack gap="xs">
          {lines.map((line) => (
            <span key={line}>{line}</span>
          ))}
          {note && <Text size="xs">{note}</Text>}
        </Stack>
      ),
      confirmLabel: t("javlibrarySync.diffs.confirm.submit"),
      danger: false,
    });
  const syncToAccount = async () => {
    if (scope !== "all") {
      const total =
        scope === "category"
          ? countOf(filter as DiffCategory)
          : [...selected.values()].filter((item) => item.category !== "owned_cloud_only").length;
      const ok = await confirmed(
        t("javlibrarySync.diffs.confirm.toCloudScopeTitle"),
        [t("javlibrarySync.diffs.confirm.toCloudScope", { total })],
        t("javlibrarySync.diffs.confirm.toCloudNote"),
      );
      if (ok) submit("to_cloud");
      return;
    }
    if (!data) return;
    const writes = data.sync_all;
    const ok = await confirmed(
      t("javlibrarySync.diffs.confirm.toCloudTitle"),
      [
        t("javlibrarySync.diffs.confirm.accountAdd", {
          owned: writes.owned_add,
          watched: writes.watched_add,
          wanted: writes.wanted_add,
        }),
        t("javlibrarySync.diffs.confirm.accountRemove", {
          watched: writes.watched_remove,
          wanted: writes.wanted_remove,
        }),
      ],
      t("javlibrarySync.diffs.confirm.toCloudNote"),
    );
    if (ok) submit("to_cloud");
  };
  const syncToLocal = async () => {
    const lines = (
      [
        ["wanted_local_only", "cancelRequests"],
        ["wanted_cloud_only", "addRequests"],
        ["watched_cloud_only", "markWatched"],
        ["watched_local_only", "unmarkWatched"],
      ] as const
    ).flatMap(([name, key]) => {
      const count = countOf(name);
      return count > 0 ? [t(`javlibrarySync.diffs.confirm.${key}`, { total: count })] : [];
    });
    // 只勾了别的类别时没有对应的分项行, 至少写明条数.
    if (lines.length === 0) {
      const total =
        scope === "selected"
          ? [...selected.values()].filter((item) => item.actions.includes("to_local")).length
          : countOf(filter as DiffCategory);
      lines.push(t("javlibrarySync.diffs.confirm.toLocalScope", { total }));
    }
    if (await confirmed(t("javlibrarySync.diffs.confirm.toLocalTitle"), lines)) submit("to_local");
  };
  const submitChoice = async () => {
    if (choice !== "to_cloud" && choice !== "want" && choice !== "ignore") return;
    const key = ({ to_cloud: "unmarkOwned", want: "wantOwned", ignore: "skip" } as const)[choice];
    const line = t(`javlibrarySync.diffs.confirm.${key}`, { total: countOf("owned_cloud_only") });
    if (await confirmed(t("javlibrarySync.diffs.choose.title"), [line])) {
      submit(choice, "owned_cloud_only");
    }
  };
  const marksText = (marks: MarkFlags) =>
    markKeys(marks)
      .map((key) => t(`javlibrarySync.diffs.marks.${key}`))
      .join(" / ");

  const scopes: Scope[] =
    filter === undefined ? ["selected", "all"] : ["selected", "category", "all"];
  return (
    <Stack gap="xs">
      <Group justify="space-between" wrap="wrap" gap="xs">
        <Title order={5}>{t("javlibrarySync.diffs.title")}</Title>
        <Group gap="xs">
          <Button
            size="xs"
            variant="default"
            loading={exportCsv.isPending}
            disabled={(data?.total ?? 0) === 0}
            onClick={() => exportCsv.mutate()}
          >
            {t("javlibrarySync.diffs.export")}
          </Button>
          <Button size="xs" variant="default" onClick={() => setHistory(true)}>
            {t("javlibrarySync.diffs.history")}
          </Button>
        </Group>
      </Group>
      <Text size="xs" c="dimmed">
        {t("javlibrarySync.diffs.hint")}
      </Text>
      {data && data.cloud_read_at == null ? (
        <Text size="sm" c="dimmed">
          {t("javlibrarySync.neverRead")}
        </Text>
      ) : (
        data?.cloud_read_at != null && (
          <Text size="xs" c="dimmed">
            {t("javlibrarySync.readAt", { time: new Date(data.cloud_read_at).toLocaleString() })}
          </Text>
        )
      )}
      <PendingSection total={data?.pending_writes ?? 0} onChanged={refresh} />
      <EnumToggle<CategoryFilter>
        options={["all", ...DIFF_CATEGORIES]}
        value={category}
        onChange={changeCategory}
        getLabel={(name) =>
          name === "all"
            ? t("javlibrarySync.diffs.all")
            : `${t(`javlibrarySync.diffs.category.${name}`)} ${data?.counts[name] ?? 0}`
        }
      />
      <Checkbox
        size="xs"
        label={t("javlibrarySync.diffs.includeSkipped")}
        checked={includeSkipped}
        onChange={(event) => {
          setIncludeSkipped(event.currentTarget.checked);
          setPage(1);
        }}
      />
      <Group gap="xs" wrap="wrap">
        <Text size="xs">{t("javlibrarySync.diffs.scope.label")}</Text>
        <EnumToggle<Scope>
          options={scopes}
          value={scope}
          onChange={setScope}
          getLabel={(name) => t(`javlibrarySync.diffs.scope.${name}`)}
          ariaLabel={t("javlibrarySync.diffs.scope.label")}
        />
        <Badge size="sm" variant={selected.size > 0 ? "light" : "outline"}>
          {t("javlibrarySync.diffs.selected", { count: selected.size })}
        </Badge>
      </Group>
      <Group gap="xs" wrap="wrap">
        <Button
          size="xs"
          disabled={
            busy ||
            !some([
              "owned_local_only",
              "watched_local_only",
              "watched_cloud_only",
              "wanted_cloud_only",
              "wanted_local_only",
              "wanted_cloud_owned",
            ])
          }
          onClick={() => void syncToAccount()}
        >
          {t("javlibrarySync.diffs.action.to_cloud")}
        </Button>
        <Button
          size="xs"
          variant="default"
          disabled={
            busy ||
            !some([
              "watched_local_only",
              "watched_cloud_only",
              "wanted_cloud_only",
              "wanted_local_only",
            ])
          }
          onClick={() => void syncToLocal()}
        >
          {t("javlibrarySync.diffs.action.to_local")}
        </Button>
        <Button
          size="xs"
          variant="default"
          disabled={busy || !some(["owned_cloud_only"])}
          onClick={() => {
            setChoice(null);
            setChoosing(true);
          }}
        >
          {t("javlibrarySync.diffs.action.choose")}
        </Button>
        <Button
          size="xs"
          variant="default"
          disabled={busy || targets.length === 0}
          onClick={() => submit("ignore")}
        >
          {t("javlibrarySync.diffs.action.ignore")}
        </Button>
      </Group>
      {items.length === 0 ? (
        <Text size="sm" c="dimmed">
          {t("javlibrarySync.diffs.empty")}
        </Text>
      ) : (
        <Table.ScrollContainer minWidth={640}>
          <Table highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <Table.Th w={36}>
                  <Checkbox
                    aria-label={t("javlibrarySync.diffs.selectPage")}
                    checked={allOnPage}
                    onChange={togglePage}
                  />
                </Table.Th>
                <Table.Th>{t("javlibrarySync.diffs.columns.number")}</Table.Th>
                <Table.Th>{t("javlibrarySync.diffs.columns.category")}</Table.Th>
                <Table.Th>{t("javlibrarySync.diffs.columns.title")}</Table.Th>
                <Table.Th>{t("javlibrarySync.diffs.columns.local")}</Table.Th>
                <Table.Th>{t("javlibrarySync.diffs.columns.cloud")}</Table.Th>
                <Table.Th>{t("javlibrarySync.diffs.columns.notes")}</Table.Th>
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((item) => (
                <Table.Tr key={rowKey(item)}>
                  <Table.Td>
                    {!item.skipped && (
                      <Checkbox
                        aria-label={t("javlibrarySync.diffs.selectRow", { number: item.number })}
                        checked={selected.has(rowKey(item))}
                        onChange={() => toggle(item)}
                      />
                    )}
                  </Table.Td>
                  <Table.Td style={{ whiteSpace: "nowrap" }}>
                    {item.url ? (
                      <Anchor href={item.url} target="_blank" rel="noreferrer" size="sm">
                        {item.number}
                      </Anchor>
                    ) : (
                      <Text size="sm">{item.number}</Text>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs">{t(`javlibrarySync.diffs.category.${item.category}`)}</Text>
                    {item.skipped && (
                      <>
                        <Badge size="xs" color={toneColor("neutral")} variant="light">
                          {t("javlibrarySync.diffs.skipped")}
                        </Badge>
                        <Text size="xs" c="dimmed">
                          {t("javlibrarySync.diffs.skippedHint")}
                        </Text>
                      </>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs" lineClamp={2}>
                      {item.title}
                    </Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs">{marksText(item.local)}</Text>
                  </Table.Td>
                  <Table.Td>
                    <Text size="xs">{marksText(item.cloud)}</Text>
                  </Table.Td>
                  <Table.Td>
                    <Group gap={4}>
                      {item.notes.map((note) => (
                        <Badge key={note} size="xs" variant="outline" color={toneColor("neutral")}>
                          {t(`javlibrarySync.diffs.note.${note}` as never)}
                        </Badge>
                      ))}
                    </Group>
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      <ListPagination
        totalPages={data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : page}
        page={page}
        onChange={(next) => setPage(next)}
      />
      <FormModal
        opened={choosing}
        onClose={() => setChoosing(false)}
        title={t("javlibrarySync.diffs.choose.title")}
        size="simple"
        onSubmit={() => void submitChoice()}
        submitting={busy}
        submitDisabled={choice === null}
        submitLabel={t("javlibrarySync.diffs.choose.confirm")}
      >
        <Radio.Group
          value={choice ?? ""}
          onChange={(value) => setChoice(value as DiffAction)}
          label={t("javlibrarySync.diffs.choose.body")}
        >
          <Stack gap="xs" mt="xs">
            {(["to_cloud", "want", "ignore"] as const).map((name) => (
              <Radio key={name} value={name} label={t(`javlibrarySync.diffs.choose.${name}`)} />
            ))}
          </Stack>
        </Radio.Group>
      </FormModal>
      <HistoryModal opened={history} onClose={() => setHistory(false)} onChanged={refresh} />
    </Stack>
  );
}
