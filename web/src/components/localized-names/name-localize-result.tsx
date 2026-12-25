import { Badge, Group, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { NameKind, NameLocalizeResult } from "@/client/types.gen";
import { exhaustiveTuple } from "@/lib/exhaustive";
import { toneColor } from "@/lib/ui-colors";
import { translationFailureLine } from "@/lib/translation-failure-line"; // (fork)

const KIND_ORDER = exhaustiveTuple<NameKind>()("actor", "series", "studio", "publisher", "title");
const FAILURE_PREVIEW = 5;

/** 「生成名称中文版」任务的结果: 各种类改了几个、机翻成功 / 失败 / 还剩多少. */
export function NameLocalizeCounts({ result }: { result: NameLocalizeResult }) {
  const { t } = useTranslation(["metadata", "tasks"]);
  const kinds = KIND_ORDER.filter((kind) => result.kinds?.[kind] != null);
  const failures = result.failures ?? [];
  return (
    <Stack gap={4}>
      {kinds.map((kind) => {
        const row = result.kinds?.[kind];
        return (
          <Group key={kind} gap="xs" wrap="wrap">
            <Text size="xs" fw={500} w={48}>
              {t(`localizedNames.kinds.${kind}`)}
            </Text>
            <Badge size="sm" variant="light" color={toneColor("success")}>
              {t("localizedNames.result.changed", { value: row?.changed ?? 0 })}
            </Badge>
            {(row?.machine_ok ?? 0) > 0 && (
              <Badge size="sm" variant="light" color={toneColor("progress")}>
                {t("localizedNames.result.machineOk", { value: row?.machine_ok })}
              </Badge>
            )}
            {(row?.machine_failed ?? 0) > 0 && (
              <Badge size="sm" variant="light" color={toneColor("danger")}>
                {t("localizedNames.result.machineFailed", { value: row?.machine_failed })}
              </Badge>
            )}
            {(row?.pending_machine ?? 0) > 0 && (
              <Badge size="sm" variant="light" color={toneColor("warning")}>
                {t("localizedNames.result.pending", { value: row?.pending_machine })}
              </Badge>
            )}
          </Group>
        );
      })}
      {result.stopped_early && (
        <Text size="xs" c="dimmed">
          {t("localizedNames.result.stoppedEarly")}
        </Text>
      )}
      {result.note && (
        <Text size="xs" c="dimmed">
          {result.note}
        </Text>
      )}
      {failures.slice(0, FAILURE_PREVIEW).map((line) => (
        <Text key={line} size="xs" c="orange">
          {translationFailureLine(t as unknown as (key: string) => string, line)}
        </Text>
      ))}
      {failures.length > FAILURE_PREVIEW && (
        <Text size="xs" c="dimmed">
          {t("localizedNames.result.moreFailures", { num: failures.length - FAILURE_PREVIEW })}
        </Text>
      )}
    </Stack>
  );
}
