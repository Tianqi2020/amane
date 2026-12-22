import { Badge, Group, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getExitStatusOptions } from "@/client/@tanstack/react-query.gen";
import type { NodeItem, NodeLineItem } from "@/client/types.gen";
import { type StatusTone, toneColor } from "@/lib/ui-colors";
import { countryName } from "./surfshark-node-label";

const REFRESH_MS = 15_000;

const LINE_STATE = {
  off: { tone: "neutral", label: "surfshark.status.off" },
  idle: { tone: "neutral", label: "surfshark.status.idle" },
  connecting: { tone: "progress", label: "surfshark.status.connecting" },
  running: { tone: "success", label: "surfshark.status.running" },
  failed: { tone: "danger", label: "surfshark.status.failed" },
} as const satisfies Record<NodeLineItem["state"], { tone: StatusTone; label: string }>;

const NODE_STATE = {
  ready: { tone: "success", label: "surfshark.status.nodeReady" },
  spare: { tone: "neutral", label: "surfshark.status.nodeSpare" },
  lost: { tone: "danger", label: "surfshark.status.nodeLost" },
} as const satisfies Record<NodeItem["state"], { tone: StatusTone; label: string }>;

/** (fork) Surfshark 节点的连接状态, 以及整站暂停的网站 (只读, 15 秒刷新一次). */
export function SurfsharkStatusCard() {
  const { t, i18n } = useTranslation("settings");
  const { data } = useQuery({ ...getExitStatusOptions(), refetchInterval: REFRESH_MS });
  const line = data?.surfshark;
  const paused = Object.entries(data?.paused ?? {});
  if (!line) return null;
  const state = LINE_STATE[line.state];

  return (
    <Stack gap={6} mb="md">
      <Group gap="xs" wrap="wrap">
        <Text size="sm" fw={500}>
          {t("surfshark.status.title")}
        </Text>
        <Badge size="sm" variant="light" color={toneColor(state.tone)}>
          {t(state.label)}
        </Badge>
        {line.retry_in_s !== undefined && line.retry_in_s > 0 && (
          <Text size="xs" c="dimmed">
            {t("surfshark.status.retry", { minutes: Math.ceil(line.retry_in_s / 60) })}
          </Text>
        )}
      </Group>
      {[line.problem, line.list_problem].map(
        (problem) =>
          problem && (
            <Text key={problem} size="xs" c={`${toneColor("warning")}.8`}>
              {problem}
            </Text>
          ),
      )}
      {(line.nodes ?? []).map((node) => (
        <Group key={node.code} gap="xs" wrap="wrap">
          <Text size="sm" miw={160}>
            {countryName(node.country_code, i18n.language)} · {node.city} ({node.code})
          </Text>
          <Badge size="sm" variant="light" color={toneColor(NODE_STATE[node.state].tone)}>
            {t(NODE_STATE[node.state].label)}
          </Badge>
          {node.barred_sites.map((site) => (
            <Badge key={site} size="sm" variant="light" color={toneColor("warning")}>
              {t("surfshark.status.barred", {
                site: t(`fields.network.surfshark.sites.$.options.${site}`),
              })}
            </Badge>
          ))}
        </Group>
      ))}
      {paused.map(([host, seconds]) => (
        <Text key={host} size="xs" c={`${toneColor("warning")}.8`}>
          {t("surfshark.status.paused", { host, minutes: Math.ceil(seconds / 60) })}
        </Text>
      ))}
    </Stack>
  );
}
