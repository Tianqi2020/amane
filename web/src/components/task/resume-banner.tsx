import { Alert, Badge, Button, Group, Stack, Text, Tooltip } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle, IconPlayerPause } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import {
  decideTaskResumeMutation,
  getTaskResumeOptions,
  getTaskResumeQueryKey,
  getTaskWorkerQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { TaskResumeRequest, TaskResumeResponse } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { invalidateTaskQueries, invalidateTaskGroupQueries } from "@/lib/connection";

/** 启动时发现上次没做完的任务 (worker 暂停等决定); 决定、普通恢复与重连后失效重读. */
function useTaskResume() {
  return useQuery(getTaskResumeOptions());
}

/** 顶栏标记: 有待决定的恢复时显示, 点击跳到任务页. */
export function ResumeBadge() {
  const { t } = useTranslation("tasks");
  const navigate = useNavigate();
  const { data } = useTaskResume();
  if (!data?.pending) return null;
  return (
    <Tooltip label={t("resume.paused")}>
      <Badge
        color="yellow"
        variant="filled"
        leftSection={<IconPlayerPause size={12} />}
        style={{ cursor: "pointer", flexShrink: 0 }}
        onClick={() => void navigate({ to: "/tasks" })}
      >
        {t("resume.badge")}
      </Badge>
    </Tooltip>
  );
}

/** 任务页顶部横幅: 上次没做完的任务, 继续 / 重新开始 / 全部放弃. */
export function ResumeBanner() {
  const { t } = useTranslation(["tasks", "common"]);
  const queryClient = useQueryClient();
  const { data } = useTaskResume();

  const doneMessage = (action: TaskResumeRequest["action"], res: TaskResumeResponse): string => {
    if (action === "continue") return t("resume.doneContinue");
    if (action === "discard") return t("resume.doneDiscard", { cancelled: res.cancelled ?? 0 });
    return t("resume.doneRestart", {
      cancelled: res.cancelled ?? 0,
      scrapes: res.resubmitted_scrapes ?? 0,
      refreshes: res.resubmitted_refreshes ?? 0,
      organizes: res.resubmitted_organizes ?? 0,
      kept: res.kept_organized ?? 0,
    });
  };

  const mutation = useMutation({
    ...decideTaskResumeMutation(),
    onSuccess: (res, vars) => {
      notifications.show({ message: doneMessage(vars.body.action, res), color: "blue" });
      void queryClient.invalidateQueries({ queryKey: getTaskResumeQueryKey() });
      void queryClient.invalidateQueries({ queryKey: getTaskWorkerQueryKey() });
      invalidateTaskQueries(queryClient);
      invalidateTaskGroupQueries(queryClient);
    },
    onError: (err) => {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
      // 409 等: 状态可能已变, 重读.
      void queryClient.invalidateQueries({ queryKey: getTaskResumeQueryKey() });
    },
  });

  if (!data?.pending) return null;

  const decide = (action: TaskResumeRequest["action"]) => mutation.mutate({ body: { action } });
  // (fork) 重新开始会清审核、解锁、重提整理且撤不回, 先确认.
  const restart = async () => {
    const ok = await confirm({
      title: t("resume.restartTitle"),
      message: t("resume.restartMessage", {
        scrape: data.scrape ?? 0,
        organize: data.organize ?? 0,
        refresh: data.refresh ?? 0,
      }),
      confirmLabel: t("resume.restart"),
    });
    if (ok) decide("restart");
  };
  const discard = async () => {
    const ok = await confirm({
      title: t("resume.discardTitle"),
      message: t("resume.discardMessage"),
      confirmLabel: t("resume.discard"),
    });
    if (ok) decide("discard");
  };

  return (
    <Alert
      color="yellow"
      icon={<IconAlertTriangle size={18} />}
      title={t("resume.title")}
      style={{ flexShrink: 0 }}
    >
      <Stack gap="xs">
        <Text size="sm">
          {t("resume.summary", {
            scrape: data.scrape ?? 0,
            organize: data.organize ?? 0,
            actor: data.actor_scrape ?? 0,
          })}
          {(data.refresh ?? 0) > 0 ? t("resume.refreshExtra", { n: data.refresh }) : ""}
          {Object.keys(data.others ?? {}).length > 0
            ? t("resume.othersExtra", {
                list: Object.entries(data.others ?? {})
                  .map(
                    ([type, n]) =>
                      `${t(`filters.${type as "scrape"}`, { defaultValue: type })} ${n}`,
                  )
                  .join(t("resume.listSeparator")),
              })
            : ""}
          {t("resume.sentenceEnd")}
          {t("resume.paused")}
        </Text>
        <Group gap="xs">
          <Tooltip label={t("resume.continueHint")}>
            <Button size="xs" loading={mutation.isPending} onClick={() => decide("continue")}>
              {t("resume.continue")}
            </Button>
          </Tooltip>
          <Tooltip label={t("resume.restartHint")} multiline w={320}>
            <Button
              size="xs"
              variant="light"
              loading={mutation.isPending}
              onClick={() => void restart()}
            >
              {t("resume.restart")}
            </Button>
          </Tooltip>
          <Button
            size="xs"
            variant="light"
            color="red"
            loading={mutation.isPending}
            onClick={() => void discard()}
          >
            {t("resume.discard")}
          </Button>
        </Group>
      </Stack>
    </Alert>
  );
}
