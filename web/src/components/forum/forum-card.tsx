import { Alert, Badge, Button, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconExternalLink } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  cancelForumLoginMutation,
  forumStatusOptions,
  forumStatusQueryKey,
  getForumLoginQueryKey,
  listTasksQueryKey,
  runForumSearchMutation,
} from "@/client/@tanstack/react-query.gen";
import type { ForumLastRun, LoginStatus, LoginWindowResponse } from "@/client/types.gen";
import { SettingsLink } from "@/components/common/settings-link";
import { confirm } from "@/lib/confirm";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, toneColor, type StatusTone } from "@/lib/ui-colors";

/** 登录状态徽标颜色: 已登录成功, 未登录是故障 (红), 需验证要注意 (黄), 未知中性. */
const LOGIN_STATE_TONE: Record<LoginStatus, StatusTone> = {
  unknown: "neutral",
  logged_in: "success",
  logged_out: "danger",
  needs_verify: "warning",
};

function formatTime(value: string | number | null | undefined): string {
  if (value == null) return "";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}

/**
 * 设置页「论坛下载」顶部的专属卡片: 登录状态 (登录在账号页)、各板块今日次数、立即搜索与最近一次任务.
 * 开关、账号密码、次数上限、窗口方式等字段由下面的表单负责.
 */
export function ForumCard() {
  const { t } = useTranslation(["forum", "common", "tasks"]);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const status = useQuery({
    ...forumStatusOptions(),
    // 登录窗口开着 2 秒一看, 搜索在跑 5 秒一看, 平时 60 秒一次 (不在后台空转)
    refetchInterval: (query) => {
      const data = query.state.data;
      if (data?.login.window.state === "running") return 2_000;
      return data?.running ? 5_000 : 60_000;
    },
  });
  const data = status.data;
  const windowState = data?.login.window.state;
  const previous = useRef(windowState);
  useEffect(() => {
    // 登录窗口刚结束: 立刻刷新一次状态 (登录结论与最近登录时间)
    if (previous.current === "running" && windowState !== "running") {
      void queryClient.invalidateQueries({ queryKey: forumStatusQueryKey() });
    }
    previous.current = windowState;
  }, [windowState, queryClient]);

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: forumStatusQueryKey() });
    void queryClient.invalidateQueries({ queryKey: getForumLoginQueryKey() });
    void queryClient.invalidateQueries({ queryKey: listTasksQueryKey() });
  };
  const cancel = useMutation({
    ...cancelForumLoginMutation(),
    onSuccess: refresh,
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  });
  const run = useMutation({
    ...runForumSearchMutation(),
    onSuccess: () => {
      notifications.show({
        message: t("forum:card.run.submitted"),
        color: notificationColor("submitted"),
      });
      refresh();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("forum:card.run.failed")),
        color: notificationColor("error"),
      }),
  });

  const login = data?.login;
  const lastRun = data?.last_run;
  return (
    <Stack gap="sm" mb="md">
      <Stack gap={4}>
        <Group gap="xs" wrap="wrap">
          <Text size="sm" fw={500}>
            {t("forum:card.login.title")}
          </Text>
          {login && (
            <Badge color={toneColor(LOGIN_STATE_TONE[login.state])} variant="light">
              {t(`forum:card.login.state.${login.state}`)}
            </Badge>
          )}
          {login && (
            <Text size="xs" c="dimmed">
              {login.last_login_at
                ? t("forum:card.login.lastLogin", { time: formatTime(login.last_login_at) })
                : t("forum:card.login.never")}
            </Text>
          )}
        </Group>
        <Text size="xs" c="dimmed">
          {t("forum:card.login.hint")}
        </Text>
        <Group gap="xs">
          {windowState === "running" && (
            <Button
              size="xs"
              variant="default"
              loading={cancel.isPending}
              onClick={() => cancel.mutate({})}
            >
              {t("forum:card.login.cancel")}
            </Button>
          )}
          <SettingsLink
            section="accounts"
            block="forumAccount"
            variant="text"
            label={t("forum:card.login.toSettings")}
          />
        </Group>
        {login && <LoginWindowNote window={login.window} />}
      </Stack>

      <Stack gap={2}>
        <Text size="sm" fw={500}>
          {t("forum:card.quota.title")}
        </Text>
        {data && data.boards.length === 0 && (
          <Text size="xs" c="dimmed">
            {t("forum:card.quota.empty")}
          </Text>
        )}
        {data?.boards.map((board) => (
          <Text key={board.board_id} size="xs" c="dimmed">
            {t(
              board.daily_limit == null ? "forum:card.quota.lineUnknown" : "forum:card.quota.line",
              {
                name: board.name || board.board_id,
                used: board.used,
                limit: board.daily_limit,
                remaining: board.remaining,
              },
            )}
          </Text>
        ))}
        {data && data.boards.length > 0 && (
          <Text size="xs" c="dimmed">
            {[
              data.boards_read_at
                ? t("forum:card.quota.readAt", { time: formatTime(data.boards_read_at) })
                : "",
              data.reset_at
                ? t("forum:card.quota.resetAt", { time: formatTime(data.reset_at) })
                : "",
            ]
              .filter(Boolean)
              .join(" · ")}
          </Text>
        )}
      </Stack>

      {lastRun && <LastRunNote lastRun={lastRun} />}

      <Group gap="xs" wrap="wrap">
        <Button
          size="xs"
          loading={run.isPending}
          disabled={data === undefined || !data.enabled || data.running}
          onClick={() => {
            // (fork) 下载计入论坛账号每日次数: 先问.
            void confirm({
              title: t("forum:card.run.button"),
              message: t("forum:card.run.confirm"),
              confirmLabel: t("forum:card.run.button"),
              danger: false,
            }).then((ok) => {
              if (ok) run.mutate({});
            });
          }}
        >
          {data?.held
            ? t("forum:card.run.held")
            : data?.running
              ? t("forum:card.run.running")
              : t("forum:card.run.button")}
        </Button>
        <Button
          size="xs"
          variant="default"
          leftSection={<IconExternalLink size={16} />}
          onClick={() => void navigate({ to: "/forum-links" })}
        >
          {t("forum:card.openLinks")}
        </Button>
        {data && !data.enabled && (
          <Text size="xs" c="dimmed">
            {t("forum:card.run.disabled")}
          </Text>
        )}
      </Group>
      {data && (
        <Stack gap={2}>
          <Text size="xs" c="dimmed">
            {t("forum:card.tracking", {
              total: data.tracking.total,
              active: data.tracking.active,
              found: data.tracking.found,
            })}
          </Text>
          {data.next_auto_run && (
            <Text size="xs" c="dimmed">
              {t("forum:card.run.nextAuto", { time: formatTime(data.next_auto_run) })}
            </Text>
          )}
          {data.retry_at && (
            <Text size="xs" c={toneColor("warning")}>
              {t("forum:card.run.retryAt", { time: formatTime(data.retry_at) })}
            </Text>
          )}
          {lastRun && (
            <Text size="xs" c="dimmed">
              {t("forum:card.lastRun", {
                id: lastRun.task_id,
                status: t(`forum:card.status.${lastRun.status}`),
                searched: lastRun.result?.searched ?? 0,
                downloaded: lastRun.result?.downloaded ?? 0,
                links: lastRun.result?.links ?? 0,
              })}
            </Text>
          )}
        </Stack>
      )}
    </Stack>
  );
}

function LoginWindowNote({ window }: { window: LoginWindowResponse }) {
  const { t } = useTranslation("forum");
  switch (window.state) {
    case "running":
      return (
        <Alert color={toneColor("progress")} variant="light">
          {t("card.login.window.running")}
        </Alert>
      );
    case "succeeded":
      return (
        <Alert color={toneColor("success")} variant="light">
          {t("card.login.window.succeeded")}
        </Alert>
      );
    case "timeout":
      return (
        <Alert color={toneColor("warning")} variant="light">
          {t("card.login.window.timeout")}
        </Alert>
      );
    case "cancelled":
      return (
        <Alert color={toneColor("neutral")} variant="light">
          {t("card.login.window.cancelled")}
        </Alert>
      );
    case "failed": {
      const reason = window.reason ?? "";
      return (
        <Alert color={toneColor("danger")} variant="light">
          {t("card.login.window.failed", {
            reason: t(`card.login.reason.${reason}` as never, { defaultValue: reason }),
          })}
        </Alert>
      );
    }
    default:
      return null;
  }
}

/** 中断原因的语气: 跳过类 (登录窗口占着浏览器 / 用户在用电脑而推迟 / 总开关关了) 不是故障, 不用红色. */
const STOP_TONE: Record<string, StatusTone> = {
  browser_busy: "warning",
  user_active: "warning",
  screen_locked: "warning",
  disabled: "neutral",
};

/** 最近一次任务的中断 / 跳过 / 失败说明; 正常做完不出现. */
function LastRunNote({ lastRun }: { lastRun: ForumLastRun }) {
  const { t } = useTranslation(["forum", "tasks"]);
  const result = lastRun.result;
  const stopped = result?.stopped ?? null;
  if (stopped === null && !result?.skipped && !lastRun.error) return null;
  const tone: StatusTone =
    stopped === null ? (lastRun.error ? "danger" : "neutral") : (STOP_TONE[stopped] ?? "danger");
  const reason =
    stopped === null
      ? (result?.skipped ?? lastRun.error ?? "")
      : t(`tasks:result.forumSearch.stopped.${stopped}` as never, { defaultValue: stopped });
  return (
    <Alert color={toneColor(tone)} variant="light">
      {t("forum:card.lastRunStopped", { id: lastRun.task_id, reason })}
    </Alert>
  );
}
