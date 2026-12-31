// (fork, Q505) 无人模式: 设置里的开关卡片与顶栏常驻标记.
import { Badge, Button, Group, Paper, Select, Stack, Text, Tooltip } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  disableUnattendedMutation,
  enableUnattendedMutation,
  getUnattendedOptions,
  getUnattendedQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";

const HOUR_CHOICES = [1, 4, 12, 24];
const FOREVER = "forever";
/** 剩余时间多久刷新一次. */
const TICK_MS = 30_000;

/** `11:32` = 11 小时 32 分. */
export function formatRemaining(until: string, now: number): string {
  const minutes = Math.max(0, Math.ceil((new Date(until).getTime() - now) / 60_000));
  return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, "0")}`;
}

function useUnattended() {
  const query = useQuery({ ...getUnattendedOptions(), refetchInterval: TICK_MS });
  const disable = useAppMutation({
    mutationOptions: disableUnattendedMutation(),
    invalidates: [getUnattendedQueryKey()],
  });
  return { state: query.data, disable };
}

export function UnattendedBadge() {
  const { t } = useTranslation("common");
  const { state, disable } = useUnattended();
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), TICK_MS);
    return () => clearInterval(timer);
  }, []);

  if (state?.active !== true) return null;
  const label = state.expires_at
    ? t("unattended.badgeLeft", { left: formatRemaining(state.expires_at, now) })
    : t("unattended.badgeForever");
  return (
    <Tooltip label={t("unattended.disable")}>
      <Badge
        component="button"
        type="button"
        color={toneColor("warning")}
        variant="filled"
        style={{ cursor: "pointer" }}
        onClick={() => disable.mutate({})}
      >
        {label}
      </Badge>
    </Tooltip>
  );
}

export function UnattendedCard() {
  const { t } = useTranslation("common");
  const { state, disable } = useUnattended();
  const [picked, setPicked] = useState<string | null>(null);
  const enable = useAppMutation({
    mutationOptions: enableUnattendedMutation(),
    invalidates: [getUnattendedQueryKey()],
  });
  if (!state) return null;
  const hours = [...new Set([...HOUR_CHOICES, state.default_hours])].sort((a, b) => a - b);
  const duration = picked ?? String(state.default_hours);
  let status = t("unattended.off");
  if (state.active) {
    status = state.expires_at
      ? t("unattended.onUntil", { time: new Date(state.expires_at).toLocaleString() })
      : t("unattended.onForever");
  }

  const open = async () => {
    const body =
      duration === FOREVER
        ? `${t("unattended.body")} ${t("unattended.foreverWarning")}`
        : t("unattended.body");
    const ok = await confirm({
      title: t("unattended.enable"),
      message: body,
      confirmLabel: t("unattended.enable"),
      danger: true,
    });
    if (ok) {
      enable.mutate({
        body: { duration_hours: duration === FOREVER ? FOREVER : Number(duration) },
      });
    }
  };

  return (
    <Paper withBorder p="md">
      <Stack gap="xs">
        <Text fw={600}>{t("unattended.title")}</Text>
        <Text size="sm">{status}</Text>
        <Group align="flex-end">
          <Select
            label={t("unattended.duration")}
            allowDeselect={false}
            value={duration}
            onChange={setPicked}
            data={[
              ...hours.map((count) => ({
                value: String(count),
                label: t("unattended.hours", { count }),
              })),
              { value: FOREVER, label: t("unattended.forever") },
            ]}
          />
          <Button variant="default" loading={enable.isPending} onClick={() => void open()}>
            {t("unattended.enable")}
          </Button>
          {state.active ? (
            <Button loading={disable.isPending} onClick={() => disable.mutate({})}>
              {t("unattended.disable")}
            </Button>
          ) : null}
        </Group>
      </Stack>
    </Paper>
  );
}
