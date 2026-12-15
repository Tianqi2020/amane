import { Badge, Group, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getExitStatusOptions } from "@/client/@tanstack/react-query.gen";
import { toneColor } from "@/lib/ui-colors";

const REFRESH_MS = 15_000;

/** 网络页顶部: 代理池各出口当前的冷却 / 不可达状态 (只读, 15 秒刷新一次). */
export function ProxyExitStatusCard() {
  const { t } = useTranslation("settings");
  const { data } = useQuery({ ...getExitStatusOptions(), refetchInterval: REFRESH_MS });
  const exits = data?.exits ?? [];

  return (
    <Stack gap={6} mb="md">
      <Text size="sm" fw={500}>
        {t("proxyExits.status.title")}
      </Text>
      {exits.length === 0 ? (
        <Text size="xs" c="dimmed">
          {t("proxyExits.status.empty")}
        </Text>
      ) : (
        exits.map((exit, index) => {
          const cooling = Object.entries(exit.cooling);
          return (
            <Group key={`${exit.name}-${index}`} gap="xs" wrap="wrap">
              <Text size="sm" fw={500} miw={96}>
                {exit.name}
              </Text>
              {exit.down_s > 0 && (
                <Badge size="sm" variant="light" color={toneColor("danger")}>
                  {t("proxyExits.status.down", { seconds: Math.ceil(exit.down_s) })}
                </Badge>
              )}
              {cooling.map(([host, seconds]) => (
                <Badge key={host} size="sm" variant="light" color={toneColor("warning")}>
                  {t("proxyExits.status.cooling", { seconds: Math.ceil(seconds), host })}
                </Badge>
              ))}
              {exit.down_s <= 0 && cooling.length === 0 && (
                <Badge size="sm" variant="light" color={toneColor("success")}>
                  {t("proxyExits.status.ok")}
                </Badge>
              )}
            </Group>
          );
        })
      )}
    </Stack>
  );
}
