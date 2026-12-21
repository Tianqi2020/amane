import { Badge, Group, ScrollArea, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { DiscardDataPackResult } from "@/client/types.gen";

/** 补写 .data 包的结果: 补写 / 已有 / 跳过 / 失败数, 以及跳过与失败的逐条原因. */
export function DiscardDataPackResultView({ result }: { result: DiscardDataPackResult }) {
  const { t } = useTranslation("tasks");
  const items = result.items ?? [];
  return (
    <Stack gap="sm">
      <Group gap="xs">
        <Badge variant="light" color="teal">
          {t("result.discardDataPack.written", { value: result.written ?? 0 })}
        </Badge>
        <Badge variant="light" color="teal">
          {t("result.discardDataPack.internalWritten", { value: result.internal_written ?? 0 })}
        </Badge>
        <Badge variant="light" color="gray">
          {t("result.discardDataPack.already", { value: result.already ?? 0 })}
        </Badge>
        <Badge variant="light" color="yellow">
          {t("result.discardDataPack.skipped", { value: result.skipped ?? 0 })}
        </Badge>
        {(result.failed ?? 0) > 0 && (
          <Badge variant="light" color="red">
            {t("result.discardDataPack.failed", { value: result.failed ?? 0 })}
          </Badge>
        )}
      </Group>
      {items.length > 0 && (
        <ScrollArea.Autosize mah={320}>
          <Stack gap={6}>
            {items.map((item) => (
              <div key={`${item.metadata_id}:${item.archive}`}>
                <Badge variant="outline" size="sm">
                  {item.number}
                </Badge>
                {item.archive ? (
                  <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
                    {item.archive}
                  </Text>
                ) : null}
                <Text size="xs">{item.reason}</Text>
              </div>
            ))}
          </Stack>
        </ScrollArea.Autosize>
      )}
      {result.truncated ? (
        <Text size="xs" c="dimmed">
          {t("result.discardDataPack.truncated")}
        </Text>
      ) : null}
    </Stack>
  );
}
