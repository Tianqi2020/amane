// (fork) 后台重新打包的开关: 现在在做什么、速度与剩余、试传, 以及开始前还缺什么.
import { Alert, Button, Group, List, Paper, Stack, Text, ThemeIcon, Title } from "@mantine/core";
import {
  IconCheck,
  IconCloudUpload,
  IconPlayerPause,
  IconPlayerPlay,
  IconPlayerStop,
  IconX,
} from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { Cloud115RepackStatus, Cloud115TransferCheck } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";
import { formatFileSize } from "@/lib/utils";
import { useRepackActions } from "./use-repack";

/** 第一次先做几份, 停下来给用户看. */
const TRIAL = 3;

export function RepackCard({ status }: { status: Cloud115RepackStatus }) {
  const { t } = useTranslation("cloud115");
  const { start, pause, abort, check } = useRepackActions();
  const working = status.counts.working ?? 0;
  const left = working + (status.counts.pending ?? 0);
  const finished = (status.counts.verified ?? 0) + (status.counts.packed ?? 0);
  const checking = status.check?.running === true;
  const pending = start.isPending || pause.isPending || abort.isPending;
  const blocked = status.blocker != null || checking || pending;
  const askAbort = () => {
    void confirm({
      title: t("repack.abort"),
      message: t("repack.abortConfirm"),
      confirmLabel: t("repack.abort"),
      danger: false,
    }).then((ok) => {
      if (ok) abort.mutate({});
    });
  };
  // 开跑就会往 115 传、把旧文件移进回收站: 先问.
  const askStart = (title: string, message: string, trial?: number) => {
    void confirm({ title, message, confirmLabel: title, danger: false }).then((ok) => {
      if (ok) start.mutate({ body: trial === undefined ? {} : { trial } });
    });
  };
  const trialLabel = t("repack.trial", { count: TRIAL });
  const startLabel = t(finished + working > 0 ? "repack.resume" : "repack.start");
  return (
    <Paper withBorder radius="md" p="md" style={{ flexShrink: 0 }}>
      <Stack gap="sm">
        <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
          <Stack gap={2} style={{ flex: "1 1 18rem", minWidth: 0 }}>
            <Title order={4}>{t("repack.title")}</Title>
            <Text size="sm" c="dimmed">
              {t("repack.hint")}
            </Text>
          </Stack>
          <Group gap="xs" style={{ flexShrink: 0, maxWidth: "100%" }}>
            <Button
              size="sm"
              variant="default"
              leftSection={<IconCloudUpload size={16} />}
              loading={check.isPending || checking}
              onClick={() => check.mutate({})}
            >
              {t("repack.check")}
            </Button>
            {(status.running || working > 0) && (
              <Button
                size="sm"
                variant="default"
                leftSection={<IconPlayerStop size={16} />}
                disabled={pending}
                onClick={askAbort}
              >
                {t("repack.abort")}
              </Button>
            )}
            {status.running ? (
              <Button
                size="sm"
                variant="default"
                leftSection={<IconPlayerPause size={16} />}
                loading={pause.isPending}
                disabled={pending}
                onClick={() => pause.mutate({})}
              >
                {t("repack.pause")}
              </Button>
            ) : (
              <>
                <Button
                  size="sm"
                  variant={finished === 0 ? "filled" : "default"}
                  disabled={blocked || left === 0}
                  onClick={() =>
                    askStart(trialLabel, t("repack.trialConfirm", { count: TRIAL }), TRIAL)
                  }
                >
                  {trialLabel}
                </Button>
                <Button
                  size="sm"
                  variant={finished === 0 ? "default" : "filled"}
                  leftSection={<IconPlayerPlay size={16} />}
                  disabled={blocked}
                  onClick={() => askStart(startLabel, t("repack.startConfirm", { count: left }))}
                >
                  {startLabel}
                </Button>
              </>
            )}
          </Group>
        </Group>
        <Text size="sm" data-testid="cloud115-repack-line">
          <StatusLine status={status} left={left} />
        </Text>
        {!status.running && status.stopped != null && (
          <Alert
            color={toneColor(status.stopped === "trial_done" ? "progress" : "warning")}
            variant="light"
          >
            {t(`repack.stopped.${status.stopped}`)}
            {status.error != null && status.error !== "" && ` (${status.error})`}
          </Alert>
        )}
        {!status.running && status.blocker != null && (
          <Text size="sm" c="dimmed">
            {t("repack.blocked", { text: status.blocker.text })}
          </Text>
        )}
        {status.check != null && <CheckResult check={status.check} />}
      </Stack>
    </Paper>
  );
}

function StatusLine({ status, left }: { status: Cloud115RepackStatus; left: number }) {
  const { t } = useTranslation("cloud115");
  const remaining = (status.sizes.pending ?? 0) + (status.sizes.working ?? 0);
  const rate = (value: number) => t("repack.rate", { size: formatFileSize(value) });
  const phase = status.running && status.phase === "off" ? "starting" : status.phase;
  const parts = [t(`repack.phase.${phase}`)];
  if (status.running && status.trial_left != null)
    parts.push(t("repack.trialLeft", { count: status.trial_left }));
  if (phase === "working" || phase === "yielding") {
    parts.push(t("repack.down", { rate: rate(status.download_rate) }));
    parts.push(t("repack.up", { rate: rate(status.upload_rate) }));
  }
  if (status.uploaded_24h > 0 || status.daily_limit > 0) {
    parts.push(
      status.daily_limit > 0
        ? t("repack.dailyOf", {
            size: formatFileSize(status.uploaded_24h),
            limit: formatFileSize(status.daily_limit),
          })
        : t("repack.daily", { size: formatFileSize(status.uploaded_24h) }),
    );
  }
  if (left > 0) parts.push(t("repack.left", { count: left, size: formatFileSize(remaining) }));
  return parts.join(" · ");
}

function CheckResult({ check }: { check: Cloud115TransferCheck }) {
  const { t } = useTranslation("cloud115");
  const failed = check.error != null || check.steps.some((step) => !step.ok);
  return (
    <Stack gap={4} data-testid="cloud115-transfer-check">
      <Text size="sm" fw={500}>
        {t(
          check.running
            ? "repack.checkRunning"
            : failed
              ? "repack.checkFailed"
              : "repack.checkPassed",
        )}
      </Text>
      <List size="sm" spacing={2} center>
        {check.steps.map((step) => (
          <List.Item
            key={step.name}
            icon={
              <ThemeIcon
                size={16}
                radius="xl"
                variant="light"
                color={toneColor(step.ok ? "success" : "danger")}
              >
                {step.ok ? <IconCheck size={12} /> : <IconX size={12} />}
              </ThemeIcon>
            }
          >
            {[step.name, step.detail].filter((part) => part !== "").join(": ")}
          </List.Item>
        ))}
      </List>
      {check.error != null && (
        <Text size="sm" c={toneColor("danger")}>
          {check.error}
        </Text>
      )}
    </Stack>
  );
}
