import {
  Alert,
  Badge,
  Button,
  Code,
  Group,
  Loader,
  Paper,
  ScrollArea,
  Stack,
  Switch,
  Text,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertCircle, IconPlayerPlay, IconPlayerStop, IconRefresh } from "@tabler/icons-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  getLlmServiceImpactOptions,
  getLlmServiceLogOptions,
  getLlmServiceLogQueryKey,
  getLlmServiceStatusQueryKey,
  restartLlmServiceMutation,
  startLlmServiceMutation,
  stopLlmServiceMutation,
} from "@/client/@tanstack/react-query.gen";
import type { ActionResult } from "@/client/types.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { useConfig } from "@/hooks/use-config";
import { useLlmServiceStatus } from "@/hooks/use-llm-service";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { formatFileSize } from "@/lib/utils";
import { LlmServiceDetect } from "./llm-service-detect";
import { toneColor } from "@/lib/ui-colors";

const CARD_POLL_MS = 5000;
const LOG_POLL_MS = 3000;
const LOG_LINES = 300;

/** 设置页「翻译 (LLM)」一节顶部: 本机翻译服务的状态、启动 / 中止 / 重启与日志. 服务命令来自下面的配置, 这里只发无参数的请求. */
export function LlmServiceCard() {
  const { t } = useTranslation("settings");
  const queryClient = useQueryClient();
  const { data: config } = useConfig();
  const managed = config?.llm?.local_service?.enabled === true;
  const { data, isLoading, error } = useLlmServiceStatus(CARD_POLL_MS);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [failure, setFailure] = useState<ActionResult | null>(null);

  const refresh = [getLlmServiceStatusQueryKey(), getLlmServiceLogQueryKey()];
  const onResult = (result: ActionResult) => {
    queryClient.setQueryData(getLlmServiceStatusQueryKey(), result.status);
    setFailure(result.ok ? null : result);
    notifications.show({
      color: result.ok ? toneColor("success") : toneColor("danger"),
      message: result.message,
      autoClose: result.ok ? 4000 : 10000,
    });
  };
  const start = useAppMutation({
    mutationOptions: startLlmServiceMutation(),
    invalidates: refresh,
    onSuccess: onResult,
  });
  const stop = useAppMutation({
    mutationOptions: stopLlmServiceMutation(),
    invalidates: refresh,
    onSuccess: onResult,
  });
  const restart = useAppMutation({
    mutationOptions: restartLlmServiceMutation(),
    invalidates: refresh,
    onSuccess: onResult,
  });
  const acting = start.isPending || stop.isPending || restart.isPending || data?.busy != null;

  const logQuery = useQuery({
    ...getLlmServiceLogOptions({ query: { lines: LOG_LINES } }),
    enabled: managed && data?.local === true,
    refetchInterval: autoRefresh ? LOG_POLL_MS : false,
  });
  const viewport = useRef<HTMLDivElement>(null);
  const logLines = logQuery.data?.lines;
  // 日志更新后滚到最新.
  useEffect(() => {
    const el = viewport.current;
    if (el && logLines) el.scrollTo({ top: el.scrollHeight });
  }, [logLines]);

  if (!managed) {
    return (
      <Alert
        variant="light"
        color={toneColor("neutral")}
        mb="md"
        icon={<IconAlertCircle size={18} />}
      >
        {t("llmService.notManaged")}
        <LlmServiceDetect />
      </Alert>
    );
  }
  if (isLoading) return <Loader size="sm" />;
  if (error || !data) {
    return (
      <Alert
        color={toneColor("danger")}
        variant="light"
        mb="md"
        icon={<IconAlertCircle size={18} />}
      >
        {extractErrorMessage(error, t("llmService.loadError"))}
      </Alert>
    );
  }
  if (!data.local) {
    return (
      <Alert
        color={toneColor("warning")}
        variant="light"
        mb="md"
        icon={<IconAlertCircle size={18} />}
      >
        {t("llmService.notLocal")}
      </Alert>
    );
  }

  /** 中止 / 重启前: 取此刻会用到 LLM 的任务数, 把后果写进确认框. */
  async function confirmDisruptive(kind: "stop" | "restart"): Promise<boolean> {
    let queued = 0;
    let running = 0;
    let known = true;
    try {
      const impact = await queryClient.fetchQuery({
        ...getLlmServiceImpactOptions(),
        staleTime: 0,
      });
      queued = impact.queued;
      running = impact.running;
    } catch {
      known = false;
    }
    return confirm({
      title: t(`llmService.${kind}ConfirmTitle`),
      message: (
        <Stack gap={6}>
          <Text size="sm">
            {known
              ? t("llmService.impactCounts", { running, queued })
              : t("llmService.impactUnknown")}
          </Text>
          <Text size="sm">{t("llmService.impactEffect")}</Text>
          <Text size="sm" c="dimmed">
            {t("llmService.impactRecover")}
          </Text>
        </Stack>
      ),
      confirmLabel: t(`llmService.${kind}`),
      danger: true,
    });
  }

  const running = data.running;
  const last = data.last_action;
  return (
    <Paper withBorder p="md" mb="md" id="llm-service-card">
      <Stack gap="sm">
        <Group gap="xs">
          <Text fw={600}>{t("llmService.title")}</Text>
          <Badge color={running ? toneColor("success") : toneColor("danger")} variant="light">
            {running ? t("llmService.stateRunning") : t("llmService.stateStopped")}
          </Badge>
          {data.busy ? (
            <Badge color={toneColor("progress")} variant="light" leftSection={<Loader size={10} />}>
              {t(`llmService.busy.${data.busy}`)}
            </Badge>
          ) : null}
        </Group>

        <Stack gap={2}>
          <Text size="sm">
            {t("llmService.port", { value: data.port ?? "-" })}
            {data.version ? ` · ${t("llmService.version", { value: data.version })}` : ""}
          </Text>
          {data.process ? (
            <Text size="sm">
              {t("llmService.process", { pid: data.process.pid })}{" "}
              <Code>{data.process.exe ?? t("llmService.exeUnknown")}</Code>
            </Text>
          ) : null}
          {running ? (
            (data.models ?? []).length > 0 ? (
              (data.models ?? []).map((m) => (
                <Text size="sm" key={m.name}>
                  {t("llmService.model", {
                    name: m.name,
                    vram: m.size_vram == null ? "-" : formatFileSize(m.size_vram),
                  })}
                  {m.expires_at ? ` · ${t("llmService.expiresAt", { value: m.expires_at })}` : ""}
                </Text>
              ))
            ) : (
              <Text size="sm" c="dimmed">
                {t("llmService.noModels")}
              </Text>
            )
          ) : null}
          {last ? (
            <Text size="sm" c={last.ok ? "dimmed" : toneColor("danger")}>
              {t("llmService.lastAction", {
                action: t(`llmService.busy.${last.action}`),
                at: new Date(last.at).toLocaleString(),
                message: last.message,
              })}
            </Text>
          ) : null}
        </Stack>

        {failure && failure.log_tail && failure.log_tail.length > 0 ? (
          <Alert
            color={toneColor("danger")}
            variant="light"
            title={failure.message}
            withCloseButton
            onClose={() => setFailure(null)}
          >
            <Code block>{failure.log_tail.join("\n")}</Code>
          </Alert>
        ) : null}

        <Group gap="sm">
          <Button
            leftSection={<IconPlayerPlay size={16} />}
            disabled={acting || running}
            loading={start.isPending}
            onClick={() => start.mutate({})}
          >
            {t("llmService.start")}
          </Button>
          <Button
            color={toneColor("danger")}
            variant="light"
            leftSection={<IconPlayerStop size={16} />}
            disabled={acting || !data.process}
            loading={stop.isPending}
            onClick={() => void confirmDisruptive("stop").then((ok) => ok && stop.mutate({}))}
          >
            {t("llmService.stop")}
          </Button>
          <Button
            variant="light"
            leftSection={<IconRefresh size={16} />}
            disabled={acting}
            loading={restart.isPending}
            onClick={() => void confirmDisruptive("restart").then((ok) => ok && restart.mutate({}))}
          >
            {t("llmService.restart")}
          </Button>
        </Group>

        <Group justify="space-between">
          <Text fw={500} size="sm">
            {t("llmService.logTitle")}
          </Text>
          <Group gap="sm">
            <Switch
              size="xs"
              checked={autoRefresh}
              onChange={(e) => setAutoRefresh(e.currentTarget.checked)}
              label={t("llmService.autoRefresh")}
            />
            <Button size="compact-xs" variant="subtle" onClick={() => void logQuery.refetch()}>
              {t("llmService.refreshLog")}
            </Button>
          </Group>
        </Group>
        {logQuery.data ? (
          <>
            <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
              {logQuery.data.path}
              {logQuery.data.exists
                ? ` · ${formatFileSize(logQuery.data.size)}${
                    logQuery.data.modified_at
                      ? ` · ${new Date(logQuery.data.modified_at).toLocaleString()}`
                      : ""
                  }${logQuery.data.truncated ? ` · ${t("llmService.logTruncated")}` : ""}`
                : ` · ${t("llmService.logMissing")}`}
            </Text>
            {logQuery.data.error ? (
              <Text size="sm" c={toneColor("danger")}>
                {t("llmService.logUnreadable", { value: logQuery.data.error })}
              </Text>
            ) : null}
            <ScrollArea h={260} viewportRef={viewport} type="auto">
              <Code block style={{ whiteSpace: "pre-wrap", wordBreak: "break-all" }}>
                {(logQuery.data.lines ?? []).join("\n") || t("llmService.logEmpty")}
              </Code>
            </ScrollArea>
          </>
        ) : logQuery.error ? (
          <Text size="sm" c={toneColor("danger")}>
            {extractErrorMessage(logQuery.error, t("llmService.logError"))}
          </Text>
        ) : (
          <Loader size="xs" />
        )}
      </Stack>
    </Paper>
  );
}
