import { Alert, Anchor, Badge, Group, Stack, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { translateActorOverviewMutation } from "@/client/@tanstack/react-query.gen";
import type { ActorResponse } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";

function formatTime(value: string | null | undefined): string | null {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

/**
 * 演员简介正文: 默认显示 (译文或原文), 翻译成功时可切换看原文并列出来源与译文信息;
 * 翻译失败时给出醒目提示和「重新翻译」入口 (单个演员).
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
  const text = translated && showOriginal ? record.source_text : actor.overview;
  const fetched = formatTime(record?.source_fetched_at);
  const translatedAt = formatTime(record?.translated_at);

  return (
    <Stack gap={6}>
      {record?.status === "failed" && (
        <Alert
          color="red"
          variant="light"
          icon={<IconAlertTriangle size={16} />}
          title={t("browse.overviewTranslation.failedTitle")}
        >
          <Group gap="xs" align="center">
            <Text size="sm">
              {t("browse.overviewTranslation.failedBody", { kind: record.error_kind ?? "other" })}
            </Text>
            <Anchor
              component="button"
              type="button"
              size="sm"
              onClick={trigger}
              disabled={retranslate.isPending}
            >
              {t("browse.overviewTranslation.retranslate")}
            </Anchor>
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
            <Anchor
              component="button"
              type="button"
              size="xs"
              onClick={trigger}
              disabled={retranslate.isPending}
            >
              {t("browse.overviewTranslation.retranslate")}
            </Anchor>
          </Group>
          <Text size="xs" c="dimmed">
            {t("browse.overviewTranslation.sourceLine", {
              site: record.source_site ?? "?",
              fetched: fetched ?? "?",
            })}
            {" · "}
            {t("browse.overviewTranslation.modelLine", {
              model: record.model ?? "?",
              at: translatedAt ?? "?",
            })}
          </Text>
        </Stack>
      )}
    </Stack>
  );
}
