import { Button, Group, Stack, Text } from "@mantine/core";
import { IconWorldSearch } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import { SettingsLink } from "@/components/common/settings-link"; // (fork)
import { BrowserBackendPanel } from "@/components/network-check/browser-backend-panel";
import { NetworkCheckPanel } from "@/components/network-check/network-check-panel";
import { useNetworkCheck } from "@/hooks/use-network-check";

/**
 * 网络检测.
 * (fork) 是 系统 › 连接与网络 的下半部分, 点「开始检测」才逐个来源探测: 这一页是「系统」的首屏, 进来多半是看登录与连接,
 * 不该每次都把所有站点请求一遍. 有结果后, 重新检测的入口在汇总里挨着「上次检测」, 同屏只有一个.
 */
export function NetworkCheckPage() {
  const { t } = useTranslation(["networkCheck", "common"]);
  const { report, checking, retryingSourceId, failed, check, retry } = useNetworkCheck();
  // 全量检测与行内重试共用同一个 mutation: 任一在途时就禁止发起第二个请求, 否则行状态会与实际请求错位.
  const busy = checking || retryingSourceId != null;
  const idle = report == null && !checking && !failed;

  return (
    <Stack gap="md" data-testid="network-check">
      <Group justify="space-between" wrap="wrap" gap="sm">
        <Stack gap={0}>
          <Text fw={600}>{t("title")}</Text>
          <Text size="sm" c="dimmed">
            {t("intro")}
          </Text>
        </Stack>
        <Group gap="xs">
          <SettingsLink
            section="network"
            variant="text"
            label={t("common:settingsLink.networkSettings")}
          />
          {idle && (
            <Button size="sm" leftSection={<IconWorldSearch size={16} />} onClick={check}>
              {t("start")}
            </Button>
          )}
        </Group>
      </Group>

      <BrowserBackendPanel />

      {!idle && (
        <NetworkCheckPanel
          report={report}
          checking={checking}
          busy={busy}
          failed={failed}
          retryingSourceId={retryingSourceId}
          onCheck={check}
          onRetry={retry}
        />
      )}
    </Stack>
  );
}
