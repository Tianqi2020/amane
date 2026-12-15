// (fork) 设置页「显示的功能」: 每个上游功能一个开关, 打开 = 显示入口, 关闭 = 隐藏入口. 切换即保存.
import { Group, Stack, Switch, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { useConfig, useUpdateConfig } from "@/hooks/use-config";
import { FEATURE_KEYS, type FeatureKey } from "@/lib/feature-visibility";

export function FeatureVisibilityCard() {
  const { t } = useTranslation("settings");
  const { data } = useConfig();
  const save = useUpdateConfig();
  const hidden = data?.ui?.hidden_features ?? [];
  const labels: Record<FeatureKey, { label: string; hint: string }> = {
    agent: { label: t("ui.features.agent.label"), hint: t("ui.features.agent.hint") },
    feeds: { label: t("ui.features.feeds.label"), hint: t("ui.features.feeds.hint") },
    saved_queries: {
      label: t("ui.features.saved_queries.label"),
      hint: t("ui.features.saved_queries.hint"),
    },
    manual: { label: t("ui.features.manual.label"), hint: t("ui.features.manual.hint") },
    comments: { label: t("ui.features.comments.label"), hint: t("ui.features.comments.hint") },
    playback: { label: t("ui.features.playback.label"), hint: t("ui.features.playback.hint") },
  };
  const toggle = (key: FeatureKey, show: boolean) => {
    const next = show ? hidden.filter((k) => k !== key) : [...hidden.filter((k) => k !== key), key];
    save.mutate({ body: { ui: { hidden_features: next } } });
  };
  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("ui.note")}
      </Text>
      {FEATURE_KEYS.map((key) => (
        <Group key={key} justify="space-between" wrap="nowrap" align="flex-start">
          <Stack gap={2} style={{ minWidth: 0 }}>
            <Text fw={500}>{labels[key].label}</Text>
            <Text size="sm" c="dimmed">
              {labels[key].hint}
            </Text>
          </Stack>
          <Switch
            checked={!hidden.includes(key)}
            disabled={data == null || save.isPending}
            onChange={(event) => toggle(key, event.currentTarget.checked)}
            aria-label={labels[key].label}
          />
        </Group>
      ))}
    </Stack>
  );
}
