import {
  Accordion,
  Alert,
  Badge,
  Button,
  Center,
  Checkbox,
  Group,
  Loader,
  Modal,
  ScrollArea,
  Stack,
  Text,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle } from "@tabler/icons-react";
import { keepPreviousData, useMutation, useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  createLegacyCleanupPreviewMutation,
  listLegacyCleanupFilmsOptions,
  submitTaskMutation,
} from "@/client/@tanstack/react-query.gen";
import type {
  LegacyCleanupFilmResponse,
  LegacyCleanupPreviewResponse,
  LibraryResponse,
} from "@/client/types.gen";
import { useConfig } from "@/hooks/use-config";
import { QueryError } from "@/components/common/query-error";
import { extractErrorMessage } from "@/lib/api-error";
import { formatFileSize } from "@/lib/utils";

/** 每次多列出的影片数: 只有列出来、看过并勾选的影片才会被清除. */
const PAGE_STEP = 200;
/** 接口单次返回的上限; 封顶后不能再加载更多. */
const MAX_LIMIT = 5000;

interface LegacyCleanupDialogProps {
  library: LibraryResponse;
  opened: boolean;
  onClose: () => void;
  /** (fork) 嵌在「清理」弹窗的页签里: 只渲染内容, 不自带 Modal. */
  embedded?: boolean;
}

/** 清除整理后留在源目录里的旧文件: 先预览, 确认后排任务. 设置里没打开「允许清除旧文件」时只给提示. */
export function LegacyCleanupDialog({
  library,
  opened,
  onClose,
  embedded = false,
}: LegacyCleanupDialogProps) {
  const { t } = useTranslation("library");
  if (embedded) return opened ? <DialogBody library={library} onClose={onClose} /> : null;
  return (
    <Modal opened={opened} onClose={onClose} title={t("legacyCleanup.title")} size="xl" centered>
      {opened ? <DialogBody library={library} onClose={onClose} /> : null}
    </Modal>
  );
}

/** 只在对话框打开时挂载: 每次打开都是一份新的预览与勾选状态. */
function DialogBody({ library, onClose }: { library: LibraryResponse; onClose: () => void }) {
  const { t } = useTranslation(["library", "common"]);
  const navigate = useNavigate();
  const { data: config } = useConfig();
  const enabled = config?.legacy_cleanup?.enabled === true;
  const [preview, setPreview] = useState<LegacyCleanupPreviewResponse | null>(null);
  const [excluded, setExcluded] = useState<ReadonlySet<number>>(new Set());

  const previewMutation = useMutation({
    ...createLegacyCleanupPreviewMutation(),
    onSuccess: (data) => {
      setPreview(data);
      setExcluded(new Set());
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const submitMutation = useMutation({
    ...submitTaskMutation(),
    onSuccess: () => {
      notifications.show({ message: t("legacyCleanup.started"), color: "blue" });
      onClose();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const { mutate: buildPreview } = previewMutation;

  useEffect(() => {
    if (enabled) buildPreview({ path: { library_id: library.id } });
  }, [enabled, library.id, buildPreview]);

  const [limit, setLimit] = useState(PAGE_STEP);
  const cleanable = useQuery({
    ...listLegacyCleanupFilmsOptions({
      path: { library_id: library.id, preview_id: preview?.preview_id ?? "" },
      query: { section: "cleanable", limit },
    }),
    enabled: preview !== null,
    placeholderData: keepPreviousData,
  });
  const reported = useQuery({
    ...listLegacyCleanupFilmsOptions({
      path: { library_id: library.id, preview_id: preview?.preview_id ?? "" },
      query: { section: "reported", limit: 500 },
    }),
    enabled: preview !== null && (preview.reported_films ?? 0) > 0,
  });

  const toggle = (id: number) =>
    setExcluded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  // 只清除列出来并勾选的影片: 没列出的 (「加载更多」之前) 不会被执行.
  const films = cleanable.data?.items ?? [];
  const selectedFilms = films.filter((film) => !excluded.has(film.media_file_id));
  const keptFilms = selectedFilms.length;
  const keptSize = selectedFilms.reduce((sum, film) => sum + film.total_size, 0);

  function confirmCleanup() {
    if (preview === null) return;
    submitMutation.mutate({
      body: {
        type: "legacy_cleanup",
        library_id: library.id,
        preview_id: preview.preview_id,
        include: selectedFilms.map((film) => film.media_file_id),
      },
    });
  }

  return (
    <>
      {!enabled ? (
        <Stack gap="sm">
          <Alert color="yellow" variant="light" icon={<IconAlertTriangle size={16} />}>
            {t("legacyCleanup.disabled")}
          </Alert>
          <Group justify="flex-end">
            <Button
              variant="light"
              onClick={() => {
                onClose();
                void navigate({ to: "/settings", search: { section: "legacy_cleanup" } });
              }}
            >
              {t("legacyCleanup.openSettings")}
            </Button>
          </Group>
        </Stack>
      ) : previewMutation.isPending || preview === null ? (
        <Center h={160}>
          {previewMutation.isError ? (
            <Text size="sm" c="red">
              {extractErrorMessage(previewMutation.error, t("common:toast.operationFailed"))}
            </Text>
          ) : (
            <Stack gap={6} align="center">
              <Loader size="sm" />
              <Text size="sm">{t("legacyCleanup.scanning")}</Text>
            </Stack>
          )}
        </Center>
      ) : (
        <Stack gap="sm">
          <Group gap="xs">
            <Badge variant="light" color="teal">
              {t("legacyCleanup.summaryFilms", { count: preview.films })}
            </Badge>
            <Badge variant="light" color="blue">
              {t("legacyCleanup.summaryFiles", { count: preview.files })}
            </Badge>
            <Badge variant="light" color="gray">
              {formatFileSize(preview.total_size)}
            </Badge>
            {(preview.reported_films ?? 0) > 0 || (preview.skipped_files ?? 0) > 0 ? (
              <Badge variant="light" color="yellow">
                {t("legacyCleanup.summarySkipped", {
                  films: preview.reported_films ?? 0,
                  files: preview.skipped_files ?? 0,
                })}
              </Badge>
            ) : null}
          </Group>
          {cleanable.isError ? (
            <QueryError error={cleanable.error} onRetry={() => void cleanable.refetch()} />
          ) : preview.films === 0 ? (
            <Text size="sm" c="dimmed">
              {t("legacyCleanup.nothing")}
            </Text>
          ) : (
            <ScrollArea.Autosize mah="42vh">
              <Accordion multiple variant="separated">
                {films.map((film) => (
                  <FilmItem
                    key={film.media_file_id}
                    film={film}
                    checked={!excluded.has(film.media_file_id)}
                    onToggle={() => toggle(film.media_file_id)}
                  />
                ))}
              </Accordion>
              {preview.films > films.length ? (
                <Group gap="xs" mt="xs">
                  <Text size="xs" c="dimmed">
                    {t("legacyCleanup.moreFilms", { count: preview.films - films.length })}
                  </Text>
                  <Button
                    size="compact-xs"
                    variant="light"
                    loading={cleanable.isFetching}
                    disabled={limit >= MAX_LIMIT}
                    onClick={() => setLimit((prev) => Math.min(prev + PAGE_STEP, MAX_LIMIT))}
                  >
                    {t("legacyCleanup.loadMore")}
                  </Button>
                </Group>
              ) : null}
            </ScrollArea.Autosize>
          )}
          {reported.isError && (
            <QueryError error={reported.error} onRetry={() => void reported.refetch()} />
          )}
          {(reported.data?.items.length ?? 0) > 0 ? (
            <Stack gap={4}>
              <Text size="sm" fw={600}>
                {t("legacyCleanup.reportedTitle")}
              </Text>
              <ScrollArea.Autosize mah="18vh">
                <Stack gap={4}>
                  {reported.data?.items.map((film) => (
                    <ReportedFilm key={film.media_file_id} film={film} />
                  ))}
                </Stack>
              </ScrollArea.Autosize>
              {reported.data && reported.data.total > reported.data.items.length && (
                <Text size="xs" c="dimmed">
                  {t("legacyCleanup.moreReported", {
                    count: reported.data.total - reported.data.items.length,
                  })}
                </Text>
              )}
            </Stack>
          ) : null}
          <Text size="xs" c="dimmed">
            {t("legacyCleanup.confirmNote")}
          </Text>
          <Group justify="space-between">
            <Text size="sm">
              {t("legacyCleanup.selected", { count: keptFilms, size: formatFileSize(keptSize) })}
            </Text>
            <Group gap="xs">
              <Button variant="default" onClick={onClose}>
                {t("common:actions.cancel")}
              </Button>
              <Button
                color="red"
                disabled={keptFilms <= 0}
                loading={submitMutation.isPending}
                onClick={confirmCleanup}
              >
                {t("legacyCleanup.confirm")}
              </Button>
            </Group>
          </Group>
        </Stack>
      )}
    </>
  );
}

function FilmItem({
  film,
  checked,
  onToggle,
}: {
  film: LegacyCleanupFilmResponse;
  checked: boolean;
  onToggle: () => void;
}) {
  const { t } = useTranslation("library");
  return (
    <Accordion.Item value={String(film.media_file_id)}>
      <Group wrap="nowrap" px="sm" gap="xs">
        <Checkbox
          checked={checked}
          onChange={onToggle}
          aria-label={film.number ?? film.source_dir}
        />
        <Accordion.Control>
          <Group gap="xs" wrap="nowrap">
            <Text size="sm" fw={600}>
              {film.number ?? "-"}
            </Text>
            <Text size="xs" c="dimmed" truncate>
              {film.source_dir}
            </Text>
            <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>
              {t("legacyCleanup.filmFiles", { count: film.files.length })} ·{" "}
              {formatFileSize(film.total_size)}
            </Text>
          </Group>
        </Accordion.Control>
      </Group>
      <Accordion.Panel>
        <Stack gap={2}>
          {film.files.map((file) => (
            <Group key={file.path} gap="xs" wrap="nowrap">
              <Badge size="xs" variant="light" color="gray">
                {t(`legacyCleanup.kinds.${file.kind}`)}
              </Badge>
              <Text size="xs" style={{ wordBreak: "break-all" }}>
                {file.path}
              </Text>
              <Text size="xs" c="dimmed" style={{ flexShrink: 0 }}>
                {formatFileSize(file.size)}
              </Text>
            </Group>
          ))}
          {film.skips.map((skip) => (
            <Text key={`${skip.reason}:${skip.path}`} size="xs" c="yellow.7">
              {skip.path ?? ""} - {t(`legacyCleanup.reasons.${skip.reason}`)}
            </Text>
          ))}
        </Stack>
      </Accordion.Panel>
    </Accordion.Item>
  );
}

function ReportedFilm({ film }: { film: LegacyCleanupFilmResponse }) {
  const { t } = useTranslation("library");
  return (
    <Stack gap={0}>
      <Text size="xs">
        <b>{film.number ?? "-"}</b> {film.source_dir}
      </Text>
      {film.film_skip ? (
        <Text size="xs" c="yellow.7">
          {t(`legacyCleanup.reasons.${film.film_skip}`)}
          {film.film_skip_detail ? ` (${film.film_skip_detail})` : ""}
        </Text>
      ) : null}
      {film.skips.map((skip) => (
        <Text key={`${skip.reason}:${skip.path}`} size="xs" c="yellow.7">
          {skip.path ?? ""} - {t(`legacyCleanup.reasons.${skip.reason}`)}
        </Text>
      ))}
    </Stack>
  );
}
