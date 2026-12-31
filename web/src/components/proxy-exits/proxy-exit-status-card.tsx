import { Badge, Group, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getExitStatusOptions } from "@/client/@tanstack/react-query.gen";
import { QueryError } from "@/components/common/query-error";
import { toneColor } from "@/lib/ui-colors";

const REFRESH_MS = 15_000;
/** 限速桶最多列这么多行 (接口已按排队数、近 1 小时发出数排好); 图床等主机多时只看最忙的. */
const MAX_BUCKET_ROWS = 20;

/** 没走代理池时的出口标签 (后端 `WebClient._exit_label`) → 文案键; 池里的出口名原样显示. */
const EXIT_LABEL_KEYS = {
  site: "proxyExits.status.exitSite",
  global: "proxyExits.status.exitGlobal",
  direct: "proxyExits.status.exitDirect",
} as const;

function isLabelledExit(exit: string): exit is keyof typeof EXIT_LABEL_KEYS {
  return Object.hasOwn(EXIT_LABEL_KEYS, exit);
}

/** 网络页顶部: 代理池各出口当前的冷却 / 不可达状态, 以及各限速桶 (主机 × 出口) 的排队数与用量 (只读, 15 秒刷新一次). */
export function ProxyExitStatusCard() {
  const { t } = useTranslation("settings");
  const query = useQuery({ ...getExitStatusOptions(), refetchInterval: REFRESH_MS });
  const { data } = query;
  const exits = data?.exits ?? [];
  const buckets = data?.buckets ?? [];

  return (
    <Stack gap={6} mb="md">
      <Text size="sm" fw={500}>
        {t("proxyExits.status.title")}
      </Text>
      {query.isError && <QueryError error={query.error} onRetry={() => void query.refetch()} />}
      {data === undefined && query.isError ? null : exits.length === 0 ? (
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
      <Text size="sm" fw={500} mt="xs">
        {t("proxyExits.status.bucketsTitle")}
      </Text>
      {data === undefined && query.isError ? null : buckets.length === 0 ? (
        <Text size="xs" c="dimmed">
          {t("proxyExits.status.bucketsEmpty")}
        </Text>
      ) : (
        buckets.slice(0, MAX_BUCKET_ROWS).map((bucket) => {
          return (
            <Group key={`${bucket.host}-${bucket.exit}`} gap="xs" wrap="wrap">
              <Text size="sm" miw={96}>
                {bucket.host} ·{" "}
                {isLabelledExit(bucket.exit) ? t(EXIT_LABEL_KEYS[bucket.exit]) : bucket.exit}
              </Text>
              {bucket.waiting > 0 && (
                <Badge size="sm" variant="light" color={toneColor("warning")}>
                  {t("proxyExits.status.waiting", { n: bucket.waiting })}
                </Badge>
              )}
              <Text size="xs" c="dimmed">
                {t("proxyExits.status.sent", { hour: bucket.sent_1h, day: bucket.sent_24h })}
              </Text>
            </Group>
          );
        })
      )}
    </Stack>
  );
}
