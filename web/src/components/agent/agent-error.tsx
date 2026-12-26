// (fork) 助理回合起不来时的提示: 运行时给的是 `HTTP 503: {"detail":"…"}` 原文, 只显示里面的说明;
// 没配置模型时说清楚去哪配.
import { Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { SettingsLink } from "@/components/common/settings-link";

function NotConfigured() {
  const { t } = useTranslation("agent");
  return (
    <Stack gap={4} align="flex-start">
      <Text size="sm">{t("notConfigured")}</Text>
      <SettingsLink
        section="accounts"
        block="agentAccount"
        variant="text"
        label={t("toSettings")}
      />
    </Stack>
  );
}

export function agentErrorMessage(message: string): ReactNode {
  const http = /^HTTP (\d+): (\{.*\})$/s.exec(message);
  if (http === null) return message;
  let detail: unknown;
  try {
    detail = (JSON.parse(http[2]) as { detail?: unknown }).detail;
  } catch {
    return message;
  }
  if (typeof detail !== "string") return message;
  return http[1] === "503" && detail.includes("未配置") ? <NotConfigured /> : detail;
}
