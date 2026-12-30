// (fork) 直接输入地址打开了已在设置里隐藏入口的功能页时, 顶部提示一条并直达设置.
import { Alert, Group, Text } from "@mantine/core";
import { IconEyeOff } from "@tabler/icons-react";
import { useLocation } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { SettingsLink } from "@/components/common/settings-link";
import { featureOfPath, useHiddenFeatures } from "@/lib/feature-visibility";
import { toneColor } from "@/lib/ui-colors";

export function FeatureHiddenNotice() {
  const { t } = useTranslation("common");
  const { pathname } = useLocation();
  const hidden = useHiddenFeatures();
  const feature = featureOfPath(pathname);
  if (feature == null || !hidden.has(feature)) return null;
  return (
    <Alert
      color={toneColor("neutral")}
      variant="light"
      icon={<IconEyeOff size={18} />}
      mb="md"
      data-feature-hidden
    >
      <Group gap="xs" wrap="wrap">
        <Text size="sm">{t("featureHidden.notice")}</Text>
        <SettingsLink section="ui" variant="text" label={t("featureHidden.open")} />
      </Group>
    </Alert>
  );
}
