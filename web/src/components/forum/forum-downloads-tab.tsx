import {
  Alert,
  Badge,
  Button,
  Center,
  Group,
  Loader,
  Stack,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import {
  IconAlertCircle,
  IconCalendarPlus,
  IconPlayerPlay,
  IconRefresh,
  IconX,
} from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getConfigQueryKey,
  listDownloadsOptions,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import type { DownloadItem } from "@/client/types.gen";
import { canHandOver, DownloadCloud, HandOverButton } from "@/components/cloud115/download-cloud";
import { EmptyState } from "@/components/common/empty-state";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { TabToolbar } from "@/components/common/tab-toolbar";
import {
  invalidateDownloadQueries,
  useDownloadActions,
} from "@/components/downloads/use-download-actions";
import { useLocalEnumPref } from "@/lib/ui-prefs";
import { extractErrorMessage } from "@/lib/api-error";
import { javlibraryFailureLabel } from "@/lib/javlibrary-failure";
import { notificationColor, toneColor } from "@/lib/ui-colors";
import { CronPicker } from "@/components/cron-picker/cron-picker";
import { localExpressionToUtc, parseCron, utcExpressionToLocal } from "@/lib/cron";

const VIEWS = ["active", "ended"] as const;
type View = (typeof VIEWS)[number];

type StartMode = "now" | "schedule";

function formatTime(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? ""
    : date.toLocaleString(undefined, {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      });
}

function StateBadge({ item }: { item: DownloadItem }) {
  const { t } = useTranslation("forum");
  if (item.status === "canceled")
    return <Badge color={toneColor("neutral")}>{t("download.list.status.canceled")}</Badge>;
  if (item.status === "done")
    return <Badge color={toneColor("success")}>{t("download.list.status.done")}</Badge>;
  const color =
    item.state === "has_links"
      ? toneColor("success")
      : item.state === "not_found"
        ? toneColor("warning")
        : toneColor("progress");
  return (
    <Stack gap={2} align="flex-start">
      <Badge color={color} data-testid={`download-state-${item.number}`}>
        {t(`download.badge.${item.state ?? "pending"}`)}
      </Badge>
      <Text size="xs" c="dimmed">
        {t(`download.list.phase.${item.phase ?? "listed"}`)}
        {item.kind === "redownload" && ` · ${t("download.badge.redownload")}`}
      </Text>
    </Stack>
  );
}

/** 论坛定时任务没开时: 询问是否开启, 并可改定时搜索时间. */
function EnableForumModal({
  opened,
  cron,
  cronLocal,
  onClose,
  onEnabled,
}: {
  opened: boolean;
  cron: string;
  cronLocal: boolean;
  onClose: () => void;
  onEnabled: () => void;
}) {
  const { t } = useTranslation(["forum", "common"]);
  const queryClient = useQueryClient();
  // (fork) 每天 / 每周的用选择器按本机时间改, 其它写法手填; 按 UTC 存的 (cronLocal 关) 前后换算.
  const picker = ["daily", "weekly"].includes(parseCron(cron).kind);
  const [value, setValue] = useState(() =>
    picker && !cronLocal ? utcExpressionToLocal(cron) : cron,
  );
  const save = useMutation({
    ...updateConfigMutation(),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
      onEnabled();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  return (
    <FormModal
      opened={opened}
      onClose={onClose}
      size="simple"
      title={t("forum:download.enable.title")}
      submitting={save.isPending}
      submitDisabled={value.trim() === ""}
      submitLabel={t("forum:download.enable.confirm")}
      onSubmit={() => {
        const stored = picker && !cronLocal ? localExpressionToUtc(value) : value.trim();
        save.mutate({ body: { forum: { enabled: true, cron: stored } } });
      }}
    >
      <Stack gap="sm">
        <Text size="sm">{t("forum:download.enable.body")}</Text>
        {picker ? (
          <CronPicker
            label={t("forum:download.enable.timeLabel")}
            value={value}
            onChange={setValue}
            kinds={["daily", "weekly"]}
          />
        ) : (
          <TextInput
            label={t(
              cronLocal ? "forum:download.enable.timeLabel" : "forum:download.enable.cronLabel",
            )}
            description={t(
              cronLocal ? "forum:download.enable.localCronHint" : "forum:download.enable.cronHint",
            )}
            value={value}
            onChange={(event) => setValue(event.currentTarget.value)}
            data-autofocus
          />
        )}
      </Stack>
    </FormModal>
  );
}

/** 链接清单的「下载列表」: 加入下载的片. 在这里选「马上开始」或「加入定时任务」, 也可重新搜索与取消. */
export function ForumDownloadsTab() {
  const { t } = useTranslation(["forum", "common", "tasks"]);
  const queryClient = useQueryClient();
  // (fork) 浏览类页面记页签与筛选
  const [view, setView] = useLocalEnumPref<View>("forum.downloads.view", VIEWS, "active");
  const query = useQuery({
    ...listDownloadsOptions(
      view === "active" ? undefined : { query: { status: ["canceled", "done"] } },
    ),
    placeholderData: (previous) => previous,
    refetchInterval: 15_000,
  });
  const downloads = useDownloadActions("list");
  const [pendingStart, setPendingStart] = useState<{
    numbers: string[];
    mode: StartMode;
  } | null>(null);
  const data = query.data;

  const startNumbers = (numbers: string[], mode: StartMode) =>
    downloads.start.mutate(
      { body: { numbers, mode } },
      {
        onError: (err) => {
          // 论坛总开关关着: 先问要不要开启 (并可改定时时间), 开了再接着做
          if (extractErrorMessage(err, "") === "forum_disabled") setPendingStart({ numbers, mode });
        },
      },
    );

  const listed = (data?.items ?? []).filter(
    (item) => item.status === "active" && item.phase === "listed",
  );
  const ready = (data?.items ?? []).filter(canHandOver).map((item) => item.number);
  return (
    <Stack gap="md" style={{ flex: 1, minHeight: 0 }}>
      <TabToolbar
        start={
          <Group gap="sm">
            <EnumToggle
              options={VIEWS}
              value={view}
              onChange={setView}
              getLabel={(option) => t(`forum:download.list.view.${option}`)}
            />
            {data && (
              <Text size="sm" c="dimmed">
                {t("forum:links.tracking.count", { count: data.total })}
              </Text>
            )}
          </Group>
        }
        end={
          view === "active" &&
          (listed.length > 0 || ready.length > 0) && (
            <>
              {ready.length > 0 && <HandOverButton numbers={ready} />}
              {listed.length > 0 && (
                <>
                  <Button
                    size="xs"
                    variant="light"
                    leftSection={<IconPlayerPlay size={14} />}
                    loading={downloads.start.isPending}
                    onClick={() =>
                      startNumbers(
                        listed.map((i) => i.number),
                        "now",
                      )
                    }
                  >
                    {t("forum:download.list.startAll", { count: listed.length })}
                  </Button>
                  <Button
                    size="xs"
                    variant="default"
                    leftSection={<IconCalendarPlus size={14} />}
                    loading={downloads.start.isPending}
                    onClick={() =>
                      startNumbers(
                        listed.map((i) => i.number),
                        "schedule",
                      )
                    }
                  >
                    {t("forum:download.list.scheduleAll", { count: listed.length })}
                  </Button>
                </>
              )}
            </>
          )
        }
      />
      {data && !data.forum.enabled && view === "active" && data.total > 0 && (
        <Alert color={toneColor("warning")} variant="light" icon={<IconAlertCircle size={16} />}>
          {t("forum:download.list.forumOff")}
        </Alert>
      )}
      {data?.forum.login_state === "needs_verify" && (
        <Alert color={toneColor("warning")} variant="light" icon={<IconAlertCircle size={16} />}>
          {t("forum:download.list.needsVerify")}
        </Alert>
      )}
      {query.isLoading && (
        <Center>
          <Loader size="sm" />
        </Center>
      )}
      {query.error && (
        <Alert color={toneColor("danger")} variant="light" icon={<IconAlertCircle size={16} />}>
          <Group gap="sm" wrap="wrap">
            <Text size="sm">{extractErrorMessage(query.error, t("forum:links.loadFailed"))}</Text>
            <Button size="xs" variant="default" onClick={() => void query.refetch()}>
              {t("forum:links.retry")}
            </Button>
          </Group>
        </Alert>
      )}
      {data && data.items.length === 0 && <EmptyState message={t("forum:download.list.empty")} />}
      {data && data.items.length > 0 && (
        <Table.ScrollContainer minWidth={520}>
          <Table highlightOnHover>
            <Table.Thead>
              <Table.Tr>
                <Table.Th>{t("forum:links.tracking.number")}</Table.Th>
                <Table.Th>{t("forum:links.tracking.status")}</Table.Th>
                <Table.Th visibleFrom="md">{t("forum:download.list.jl")}</Table.Th>
                <Table.Th visibleFrom="sm">{t("forum:download.list.links")}</Table.Th>
                <Table.Th visibleFrom="md">{t("forum:download.list.added")}</Table.Th>
                <Table.Th>{t("forum:links.tracking.nextSearch")}</Table.Th>
                <Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {data.items.map((item) => (
                <Table.Tr key={item.number}>
                  <Table.Td>
                    <Text size="sm" ff="monospace">
                      {item.number}
                    </Text>
                    {item.title && (
                      <Text size="xs" c="dimmed" lineClamp={1} maw={260}>
                        {item.title}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td>
                    <Stack gap={4} align="flex-start">
                      <StateBadge item={item} />
                      <DownloadCloud item={item} />
                    </Stack>
                  </Table.Td>
                  <Table.Td visibleFrom="md">
                    <Text size="xs">{t(`forum:download.list.jlState.${item.jl_state}`)}</Text>
                    {item.jl_error && (
                      <Text size="xs" c={toneColor("danger")}>
                        {javlibraryFailureLabel(t as never, item.jl_error)}
                      </Text>
                    )}
                  </Table.Td>
                  <Table.Td visibleFrom="sm">
                    {(item.link_count ?? 0) > 0
                      ? t("forum:download.list.linkCount", {
                          count: item.link_count,
                          quality: item.best_quality ?? t("forum:links.quality.unknown"),
                        })
                      : t("forum:links.tracking.none")}
                  </Table.Td>
                  <Table.Td visibleFrom="md">{formatTime(item.created_at)}</Table.Td>
                  <Table.Td>
                    {item.status === "active"
                      ? formatTime(item.next_search_at) || t("forum:links.tracking.none")
                      : t("forum:links.tracking.none")}
                  </Table.Td>
                  <Table.Td>
                    {item.status === "active" && (
                      <Group gap={4} wrap="nowrap" justify="flex-end">
                        {item.phase === "listed" ? (
                          <>
                            <Button
                              size="compact-xs"
                              variant="light"
                              leftSection={<IconPlayerPlay size={12} />}
                              onClick={() => startNumbers([item.number], "now")}
                            >
                              {t("forum:download.list.startNow")}
                            </Button>
                            <Button
                              size="compact-xs"
                              variant="default"
                              leftSection={<IconCalendarPlus size={12} />}
                              onClick={() => startNumbers([item.number], "schedule")}
                            >
                              {t("forum:download.list.schedule")}
                            </Button>
                          </>
                        ) : (
                          <Button
                            size="compact-xs"
                            variant="default"
                            leftSection={<IconRefresh size={12} />}
                            loading={downloads.researching}
                            onClick={() => downloads.research([item.number])}
                          >
                            {t("forum:download.list.research")}
                          </Button>
                        )}
                        <HintedActionIcon
                          variant="subtle"
                          color={toneColor("neutral")}
                          label={t("forum:download.action.cancel")}
                          loading={downloads.canceling}
                          onClick={() => downloads.cancel([item.number])}
                        >
                          <IconX size={16} />
                        </HintedActionIcon>
                      </Group>
                    )}
                  </Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
      {pendingStart && data && (
        <EnableForumModal
          key={pendingStart.numbers.join(",")}
          opened
          cron={data.forum.cron}
          cronLocal={data.forum.cron_local}
          onClose={() => setPendingStart(null)}
          onEnabled={() => {
            const next = pendingStart;
            setPendingStart(null);
            invalidateDownloadQueries(queryClient);
            startNumbers(next.numbers, next.mode);
          }}
        />
      )}
    </Stack>
  );
}
