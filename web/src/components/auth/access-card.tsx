// (fork, Q501 / Q505) 设置「访问」一节顶部: 已配对的浏览器与无人模式.
import { Badge, Button, Group, Paper, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  listUiSessionsOptions,
  listUiSessionsQueryKey,
  revokeOtherUiSessionsMutation,
  revokeUiSessionMutation,
} from "@/client/@tanstack/react-query.gen";
import { UnattendedCard } from "@/components/auth/unattended";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";

function PairedBrowsers() {
  const { t } = useTranslation("common");
  const { data } = useQuery(listUiSessionsOptions());
  const revoke = useAppMutation({
    mutationOptions: revokeUiSessionMutation(),
    invalidates: [listUiSessionsQueryKey()],
  });
  const revokeOthers = useAppMutation({
    mutationOptions: revokeOtherUiSessionsMutation(),
    invalidates: [listUiSessionsQueryKey()],
  });
  if (!data) return null;
  const ask = async (title: string, run: () => void) => {
    if (
      await confirm({
        title,
        message: t("uiSession.revokeConfirm"),
        confirmLabel: title,
        danger: true,
      })
    ) {
      run();
    }
  };
  return (
    <Paper withBorder p="md">
      <Stack gap="xs">
        <Text fw={600}>{t("uiSession.listTitle")}</Text>
        {data.items.length === 0 ? (
          <Text size="sm" c="dimmed">
            {t("uiSession.none")}
          </Text>
        ) : null}
        {data.items.map((item) => (
          <Group key={item.id} justify="space-between">
            <Group gap="xs">
              <Text size="sm">{item.label}</Text>
              {item.client ? (
                <Text size="sm" c="dimmed">
                  {item.client}
                </Text>
              ) : null}
              {item.current ? <Badge variant="light">{t("uiSession.current")}</Badge> : null}
              <Text size="xs" c="dimmed">
                {t("uiSession.lastSeen", { time: new Date(item.last_seen_at).toLocaleString() })}
              </Text>
            </Group>
            <Button
              size="compact-sm"
              variant="default"
              onClick={() =>
                void ask(t("uiSession.revoke"), () =>
                  revoke.mutate({ path: { session_id: item.id } }),
                )
              }
            >
              {t("uiSession.revoke")}
            </Button>
          </Group>
        ))}
        {data.items.some((item) => !item.current) ? (
          <Group>
            <Button
              size="xs"
              variant="default"
              onClick={() => void ask(t("uiSession.revokeOthers"), () => revokeOthers.mutate({}))}
            >
              {t("uiSession.revokeOthers")}
            </Button>
          </Group>
        ) : null}
      </Stack>
    </Paper>
  );
}

export function AccessCard() {
  return (
    <Stack gap="md">
      <PairedBrowsers />
      <UnattendedCard />
    </Stack>
  );
}
