import { Alert, Anchor, Badge, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { translateActorOverviewMutation } from "@/client/@tanstack/react-query.gen";
import type { ActorResponse } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";

const FAILURE_KINDS = [
  "unreachable",
  "timeout",
  "http_error",
  "model_not_found",
  "invalid_output",
  "names_altered",
  "other",
] as const;

function formatTime(value: string | null | undefined): string | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toLocaleString();
}

/**
 * 演员简介正文: `overview` 是显示值 (译文对应当前原文时为译文, 否则是原文), 原文与来源在 `overview_source`.
 * 译文生效时可切换看原文并列出来源与译文信息; 翻译失败时给出醒目提示和「重新翻译」入口 (单个演员);
 * 简介被锁定时不提供重新翻译.
 */
export function ActorOverviewBody({
  actor,
  onQueued,
}: {
  actor: ActorResponse;
  onQueued: () => void;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const [showOriginal, setShowOriginal] = useState(false);
  const record = actor.overview_translation;
  const source = actor.overview_source;
  // 锁只防重刮覆盖原文; 只有用户手写的文字不翻译.
  const locked = source?.kind === "manual";
  const retranslate = useMutation({
    ...translateActorOverviewMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("browse.overviewTranslation.queued") });
      onQueued();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const trigger = () => retranslate.mutate({ path: { actor_id: actor.id } });
  const translated = record?.status === "ok";
  const text = translated && showOriginal && source ? source.text : actor.overview;
  const fetched = formatTime(source?.fetched_at);
  const translatedAt = formatTime(record?.translated_at);
  // (fork) 译后检查的毛病记成 `quality:…`, 译文照用, 和「重新翻译没成功」分开提示.
  const flaws = record?.error_kind?.startsWith("quality:")
    ? record.error_kind.slice("quality:".length).split(",")
    : null;
  const kind = FAILURE_KINDS.find((k) => k === record?.error_kind) ?? "other";
  const retranslateLink = !locked && (
    <Anchor
      component="button"
      type="button"
      size="xs"
      onClick={trigger}
      disabled={retranslate.isPending}
    >
      {t("browse.overviewTranslation.retranslate")}
    </Anchor>
  );
  const sourceParts = [
    source?.site ? t("browse.overviewTranslation.sourceSite", { site: source.site }) : null,
    source?.kind === "manual" ? t("browse.overviewTranslation.sourceManual") : null,
    fetched ? t("browse.overviewTranslation.sourceFetched", { fetched }) : null,
  ].filter((v): v is string => v != null);

  return (
    <Stack gap={6}>
      {record?.status === "ok" && flaws && (
        <Alert
          color="yellow"
          variant="light"
          icon={<IconAlertTriangle size={16} />}
          title={t("browse.overviewTranslation.flawedTitle")}
        >
          <Group gap="xs" align="center">
            <Text size="sm">
              {flaws
                .map((code) =>
                  t(`browse.overviewTranslation.flaw.${code}`, { defaultValue: code }),
                )
                .join(" · ")}
            </Text>
            {retranslateLink}
          </Group>
        </Alert>
      )}
      {record?.status === "ok" && record.error_kind && !flaws && (
        <Alert
          color="yellow"
          variant="light"
          icon={<IconAlertTriangle size={16} />}
          title={t("browse.overviewTranslation.retranslateRejectedTitle")}
        >
          <Group gap="xs" align="center">
            <Text size="sm">
              {t("browse.overviewTranslation.retranslateRejectedBody", {
                reason: t(`browse.overviewTranslation.failureKind.${kind}`),
              })}
            </Text>
            {retranslateLink}
          </Group>
        </Alert>
      )}
      {record?.status === "failed" && (
        <Alert
          color="red"
          variant="light"
          icon={<IconAlertTriangle size={16} />}
          title={t("browse.overviewTranslation.failedTitle")}
        >
          <Group gap="xs" align="center">
            <Text size="sm">
              {t("browse.overviewTranslation.failedBody", {
                reason: t(`browse.overviewTranslation.failureKind.${kind}`),
              })}
            </Text>
            {retranslateLink}
          </Group>
        </Alert>
      )}
      <Text size="sm" style={{ whiteSpace: "pre-wrap" }}>
        {text}
      </Text>
      {translated && record && (
        <Stack gap={2}>
          <Group gap="xs">
            <Badge size="xs" variant="light" color={showOriginal ? "gray" : "teal"}>
              {showOriginal
                ? t("browse.overviewTranslation.original")
                : t("browse.overviewTranslation.translated")}
            </Badge>
            <Anchor
              component="button"
              type="button"
              size="xs"
              onClick={() => setShowOriginal((v) => !v)}
            >
              {showOriginal
                ? t("browse.overviewTranslation.showTranslated")
                : t("browse.overviewTranslation.showOriginal")}
            </Anchor>
            {retranslateLink}
          </Group>
          <Text size="xs" c="dimmed">
            {sourceParts.join(" · ")}
            {sourceParts.length > 0 && " · "}
            {record.model
              ? t("browse.overviewTranslation.modelLine", { model: record.model })
              : t("browse.overviewTranslation.convertedLine")}
            {translatedAt &&
              ` · ${t("browse.overviewTranslation.translatedAt", { at: translatedAt })}`}
          </Text>
        </Stack>
      )}
    </Stack>
  );
}
