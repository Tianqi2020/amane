// (fork) 概况里的登录状态: 只读, 登录与退出都在「设置 › 账号与密钥」.
import { Group, Paper, Stack, Text, Title } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { Cloud115Login } from "@/client/types.gen";
import { SettingsLink } from "@/components/common/settings-link";
import { toneColor } from "@/lib/ui-colors";
import { formatTime } from "./format";

export function LoginStatusCard({ login }: { login: Cloud115Login | null }) {
  const { t } = useTranslation("cloud115");
  return (
    <Paper withBorder radius="md" p="md" data-testid="cloud115-login-status">
      <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
        <Stack gap={2} style={{ flex: "1 1 16rem", minWidth: 0 }}>
          <Title order={4}>{t("login.title")}</Title>
          {login !== null ? (
            <>
              <Text size="sm" fw={600}>
                {login.user_name ?? login.user_id}
              </Text>
              <Text size="xs" c="dimmed">
                {t("login.since", {
                  time: formatTime(login.logged_in_at),
                  app: t(`app.${login.app}`),
                })}
              </Text>
            </>
          ) : (
            <Text size="sm" c={toneColor("warning")}>
              {t("login.notLoggedIn")}
            </Text>
          )}
        </Stack>
        <SettingsLink
          section="accounts"
          block="cloud115Account"
          variant="text"
          label={t(login !== null ? "login.manage" : "login.toSettings")}
        />
      </Group>
    </Paper>
  );
}
