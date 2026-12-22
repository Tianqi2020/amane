import {
  Alert,
  Badge,
  Box,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Modal,
  ScrollArea,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle, IconSearch } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useVisitText } from "@/lib/ui-prefs";
import { useTranslation } from "react-i18next";
import {
  getImageTrashOptions,
  getImageTrashQueryKey,
  restoreImageTrashMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  LibraryResponse,
  RestoreResult,
  TrashBatchKind,
  TrashBatchListing,
  TrashEntry,
} from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { formatFileSize } from "@/lib/utils";

interface ImageTrashPanelProps {
  /** (fork) 嵌在「清理」弹窗的页签里: 只渲染内容, 不自带 Modal. */
  embedded?: boolean;
  library: LibraryResponse;
  opened: boolean;
  onClose: () => void;
}

/** 选中键: 批次名不含 `/`, 与相对路径拼接后唯一. */
function entryKey(batch: string, path: string): string {
  return `${batch}/${path}`;
}

/** 选中键对应的原位置相对路径; 批次名不含 `/`, 第一个 `/` 之后即相对路径. */
function pathOf(key: string): string {
  return key.slice(key.indexOf("/") + 1);
}

function splitPath(path: string): { dir: string; name: string } {
  const index = path.lastIndexOf("/");
  return index < 0
    ? { dir: "", name: path }
    : { dir: path.slice(0, index + 1), name: path.slice(index + 1) };
}

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** 批次开始时间的本地短格式 `MM-DD HH:mm`. */
function formatBatchTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function removeKeys(selected: ReadonlySet<string>, keys: string[]): Set<string> {
  const next = new Set(selected);
  for (const key of keys) next.delete(key);
  return next;
}

function addKeys(selected: ReadonlySet<string>, keys: string[]): Set<string> {
  const next = new Set(selected);
  const claimed = new Set<string>();
  for (const key of keys) {
    const path = pathOf(key);
    if (claimed.has(path)) continue;
    claimed.add(path);
    for (const other of next) {
      if (pathOf(other) === path) next.delete(other);
    }
    next.add(key);
  }
  return next;
}

interface VisibleBatch {
  batch: TrashBatchListing;
  entries: TrashEntry[];
}

export function ImageTrashPanel({
  library,
  opened,
  onClose,
  embedded = false,
}: ImageTrashPanelProps) {
  const { t } = useTranslation(["library", "common"]);
  const queryClient = useQueryClient();
  const [search, setSearch] = useVisitText("library.imageTrash.search"); // (fork) 搜索词刷新后还在, 离开后清空
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [failures, setFailures] = useState<RestoreResult[]>([]);

  const query = useQuery({
    ...getImageTrashOptions({ path: { library_id: library.id } }),
    enabled: opened,
    refetchOnWindowFocus: false,
  });
  const restoreMutation = useMutation(restoreImageTrashMutation());

  const kindLabels: Record<TrashBatchKind, string> = {
    organize: t("imageTrash.kinds.organize"),
    file_marks: t("imageTrash.kinds.file_marks"),
    duplicate: t("imageTrash.kinds.duplicate"),
    restore: t("imageTrash.kinds.restore"),
    poster_upscale: t("imageTrash.kinds.poster_upscale"),
    legacy_cleanup: t("imageTrash.kinds.legacy_cleanup"),
    discard: t("imageTrash.kinds.discard"),
    delete: t("imageTrash.kinds.delete"),
    unknown: t("imageTrash.kinds.unknown"),
  };

  // 搜索只作用于显示: 不匹配的行不渲染, 组内无匹配的整组隐藏.
  const visible: VisibleBatch[] = useMemo(() => {
    const needle = search.trim().toLowerCase();
    const batches = query.data?.batches ?? [];
    return batches
      .map((batch) => ({
        batch,
        entries: needle
          ? batch.entries.filter((entry) => entry.path.toLowerCase().includes(needle))
          : batch.entries,
      }))
      .filter((group) => group.entries.length > 0);
  }, [query.data, search]);

  const visibleKeys = useMemo(
    () =>
      visible.flatMap((group) =>
        group.entries.map((entry) => entryKey(group.batch.name, entry.path)),
      ),
    [visible],
  );
  // 已选数量与还原范围都只含当前显示的行, 搜索隐藏的行不会被误还原.
  const selectedVisible = visibleKeys.filter((key) => selected.has(key));

  // 同一原位置只能还原一个版本: 勾选某个版本时取消其它批次里同一路径的版本;
  // 一次勾选多个且其中含同一路径时, 保留靠前 (较新批次) 的一个.
  function setKeys(keys: string[], checked: boolean) {
    setSelected((prev) => (checked ? addKeys(prev, keys) : removeKeys(prev, keys)));
  }

  function invertVisible() {
    setSelected((prev) => {
      const removed = visibleKeys.filter((key) => prev.has(key));
      const added = visibleKeys.filter((key) => !prev.has(key));
      return addKeys(removeKeys(prev, removed), added);
    });
  }

  async function handleRestore() {
    const items = visible.flatMap((group) =>
      group.entries
        .filter((entry) => selected.has(entryKey(group.batch.name, entry.path)))
        .map((entry) => ({ batch: group.batch.name, path: entry.path })),
    );
    if (items.length === 0) return;
    const overwritten = visible.reduce(
      (sum, group) =>
        sum +
        group.entries.filter(
          (entry) => entry.original_exists && selected.has(entryKey(group.batch.name, entry.path)),
        ).length,
      0,
    );
    const ok = await confirm({
      title: t("imageTrash.confirmTitle"),
      message: t("imageTrash.confirmDesc", { num: items.length, existing: overwritten }),
      confirmLabel: t("imageTrash.restore"),
      danger: false,
    });
    if (!ok) return;
    restoreMutation.mutate(
      { path: { library_id: library.id }, body: { items } },
      {
        onSuccess: (data) => {
          const failed = data.results.filter((result) => result.outcome === "failed");
          setFailures(failed);
          setKeys(
            data.results
              .filter((result) => result.outcome !== "failed")
              .map((result) => entryKey(result.batch, result.path)),
            false,
          );
          notifications.show({
            message: t("imageTrash.result", {
              restored: data.restored,
              missing: data.missing,
              failed: data.failed,
            }),
            color: data.failed > 0 || data.missing > 0 ? "yellow" : "teal",
          });
          void queryClient.invalidateQueries({
            queryKey: getImageTrashQueryKey({ path: { library_id: library.id } }),
          });
        },
        onError: (err) =>
          notifications.show({
            message: extractErrorMessage(err, t("common:toast.operationFailed")),
            color: "red",
          }),
      },
    );
  }

  const total = query.data?.batches.reduce((sum, batch) => sum + batch.entries.length, 0) ?? 0;

  const content = (
    <>
      {query.isLoading ? (
        <Center h={200}>
          <Loader size="sm" />
        </Center>
      ) : query.isError ? (
        <Alert color="red" variant="light" icon={<IconAlertTriangle size={16} />}>
          {extractErrorMessage(query.error, t("common:toast.operationFailed"))}
        </Alert>
      ) : total === 0 ? (
        <Center h={160}>
          <Text size="sm" c="dimmed" ta="center">
            {t("imageTrash.empty")}
          </Text>
        </Center>
      ) : (
        <Stack gap="sm">
          <Text size="xs" c="dimmed">
            {t("imageTrash.hint")}
          </Text>
          {query.data?.truncated ? (
            <Alert color="yellow" variant="light" icon={<IconAlertTriangle size={16} />}>
              {t("imageTrash.truncated", { num: total })}
            </Alert>
          ) : null}
          <Group gap="xs" wrap="wrap">
            <TextInput
              style={{ flex: 1, minWidth: 180 }}
              size="xs"
              leftSection={<IconSearch size={14} />}
              placeholder={t("imageTrash.searchPlaceholder")}
              value={search}
              onChange={(event) => setSearch(event.currentTarget.value)}
            />
            <Button size="xs" variant="default" onClick={() => setKeys(visibleKeys, true)}>
              {t("imageTrash.selectAll")}
            </Button>
            <Button size="xs" variant="default" onClick={invertVisible}>
              {t("imageTrash.invert")}
            </Button>
            <Text size="xs" c="dimmed">
              {t("imageTrash.selected", { num: selectedVisible.length })}
            </Text>
            <Button
              size="xs"
              disabled={selectedVisible.length === 0}
              loading={restoreMutation.isPending}
              onClick={() => void handleRestore()}
            >
              {t("imageTrash.restoreSelected")}
            </Button>
          </Group>
          {failures.length > 0 ? (
            <Alert
              color="red"
              variant="light"
              icon={<IconAlertTriangle size={16} />}
              title={t("imageTrash.failedTitle", { num: failures.length })}
              withCloseButton
              onClose={() => setFailures([])}
            >
              <Stack gap={2}>
                {failures.map((failure) => (
                  <Text key={entryKey(failure.batch, failure.path)} size="xs">
                    {failure.path}: {failure.error ?? t("common:toast.operationFailed")}
                  </Text>
                ))}
              </Stack>
            </Alert>
          ) : null}
          <ScrollArea h={{ base: "52vh", sm: "46vh" }} type="auto">
            {visible.length === 0 ? (
              <Center h={80}>
                <Text size="sm" c="dimmed">
                  {t("imageTrash.noMatch")}
                </Text>
              </Center>
            ) : (
              <Stack gap="md">
                {visible.map((group) => {
                  const keys = group.entries.map((entry) => entryKey(group.batch.name, entry.path));
                  const count = keys.filter((key) => selected.has(key)).length;
                  return (
                    <Box key={group.batch.name}>
                      <Checkbox
                        size="xs"
                        mb={4}
                        checked={count === keys.length}
                        indeterminate={count > 0 && count < keys.length}
                        onChange={(event) => setKeys(keys, event.currentTarget.checked)}
                        label={
                          <Text size="sm" fw={600}>
                            {t("imageTrash.groupTitle", {
                              kind: kindLabels[group.batch.manifest.kind],
                              time: formatBatchTime(group.batch.manifest.started_at),
                              num: group.entries.length,
                            })}
                          </Text>
                        }
                      />
                      <Stack gap={2} pl="lg">
                        {group.entries.map((entry) => {
                          const key = entryKey(group.batch.name, entry.path);
                          const { dir, name } = splitPath(entry.path);
                          return (
                            <Group key={key} gap="xs" wrap="nowrap" justify="space-between">
                              <Checkbox
                                size="xs"
                                checked={selected.has(key)}
                                onChange={(event) => setKeys([key], event.currentTarget.checked)}
                                label={
                                  <Text size="xs" style={{ wordBreak: "break-all" }}>
                                    <Text span c="dimmed" size="xs">
                                      {dir}
                                    </Text>
                                    <Text span fw={600} size="xs">
                                      {name}
                                    </Text>
                                  </Text>
                                }
                              />
                              <Group gap="xs" wrap="nowrap">
                                {entry.original_exists ? (
                                  <Badge size="xs" color="yellow" variant="light">
                                    {t("imageTrash.originalExists")}
                                  </Badge>
                                ) : null}
                                <Text size="xs" c="dimmed" w={64} ta="right">
                                  {formatFileSize(entry.size)}
                                </Text>
                              </Group>
                            </Group>
                          );
                        })}
                      </Stack>
                    </Box>
                  );
                })}
              </Stack>
            )}
          </ScrollArea>
        </Stack>
      )}
    </>
  );
  if (embedded) return content;
  return (
    <Modal opened={opened} onClose={onClose} title={t("imageTrash.title")} size="xl" centered>
      {content}
    </Modal>
  );
}
