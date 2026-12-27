import { Badge, Group, Stack, Text, Tooltip } from "@mantine/core";
import { IconAlertTriangle, IconCheck, IconMinus } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { CompletenessEntry } from "@/client/types.gen";

const STATE_STYLE = {
  present: { color: "teal", Icon: IconCheck },
  missing: { color: "yellow", Icon: IconAlertTriangle },
  source_none: { color: "gray", Icon: IconMinus },
} as const satisfies Record<CompletenessEntry["state"], unknown>;

/** 详情页的完整度清单: 逐项显示有 / 没刮到 / 来源没有, 必需项加粗. */
export function CompletenessDetail({
  entries,
  notes,
  onOpenRecords,
}: {
  entries: CompletenessEntry[];
  /** (fork) 项 → 缺在哪的一句话 (悬停看); 有记录的项点开看逐站记录. */
  notes?: Partial<Record<CompletenessEntry["item"], string>>;
  onOpenRecords?: () => void;
}) {
  const { t } = useTranslation("metadata");
  const countRequired = (state: CompletenessEntry["state"]) =>
    entries.filter((entry) => entry.required && entry.state === state).length;
  const missing = countRequired("missing");
  const sourceNone = countRequired("source_none");
  return (
    <Stack gap={4}>
      <Text size="sm" c={missing > 0 ? "yellow.7" : "dimmed"}>
        {missing === 0 && sourceNone === 0 && t("completeness.detailComplete")}
        {missing > 0 && t("completeness.detailSummary", { count: missing })}
        {missing > 0 && sourceNone > 0 && " / "}
        {sourceNone > 0 && t("completeness.detailSourceNone", { count: sourceNone })}
      </Text>
      <Group gap={6}>
        {entries.map((entry) => {
          const { color, Icon } = STATE_STYLE[entry.state];
          return (
            <Tooltip
              key={entry.item}
              label={[
                `${t(`completeness.state.${entry.state}`)}${entry.required ? ` / ${t("completeness.required")}` : ""}`,
                notes?.[entry.item],
              ]
                .filter(Boolean)
                .join(": ")}
              multiline
              maw={360}
            >
              <Badge
                size="sm"
                color={color}
                variant={entry.state === "present" ? "light" : "filled"}
                fw={entry.required ? 700 : 400}
                leftSection={<Icon size={11} />}
                style={{
                  textTransform: "none",
                  cursor: notes?.[entry.item] && onOpenRecords ? "pointer" : undefined,
                }}
                onClick={notes?.[entry.item] ? onOpenRecords : undefined}
              >
                {t(`completeness.items.${entry.item}`)}
                {entry.state === "source_none" ? ` (${t("completeness.sourceNone")})` : ""}
                {entry.reason
                  ? ` (${t("completeness.actorsUnknown.label")}: ${t(`completeness.actorsUnknown.${entry.reason}`)})`
                  : ""}
              </Badge>
            </Tooltip>
          );
        })}
      </Group>
      <Text size="xs" c="dimmed">
        {t("completeness.detailHint")}
      </Text>
    </Stack>
  );
}
