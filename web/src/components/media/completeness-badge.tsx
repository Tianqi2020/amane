import { Badge, List, Stack, Text, Tooltip } from "@mantine/core";
import { IconAlertTriangle, IconMinus } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { CompletenessItem, MetadataListItem } from "@/client/types.gen";
import { OverlayChip, OverlayChipLabel } from "@/components/media/overlay-chip";

type CompletenessMarks = Pick<
  MetadataListItem,
  "missing" | "missing_source_none" | "actors_unknown"
>;

/** 角标内容: 还可能补上的缺项数; 缺的全是来源没有的只标「来源没有」; 不缺返回 null. */
function useBadge(marks: CompletenessMarks) {
  const { t } = useTranslation("metadata");
  const missing = marks.missing?.length ?? 0;
  const count = missing - (marks.missing_source_none?.length ?? 0);
  if (missing === 0) return null;
  return count > 0
    ? { label: t("completeness.badge", { count }), color: "yellow", Icon: IconAlertTriangle }
    : { label: t("completeness.sourceNone"), color: "gray", Icon: IconMinus };
}

/** 悬停提示: 缺哪几项, 其中来源本来就没有的单独标出. */
function MissingList({ marks }: { marks: CompletenessMarks }) {
  const { t } = useTranslation("metadata");
  const sourceNone = new Set<CompletenessItem>(marks.missing_source_none ?? []);
  return (
    <Stack gap={2}>
      <Text size="xs" fw={600}>
        {t("completeness.badgeTitle", { count: marks.missing?.length ?? 0 })}
      </Text>
      <List size="xs" listStyleType="none" spacing={0}>
        {(marks.missing ?? []).map((item) => (
          <List.Item key={item}>
            {t(`completeness.items.${item}`)}
            {sourceNone.has(item) ? ` (${t("completeness.sourceNone")})` : ""}
            {item === "actors" && marks.actors_unknown
              ? ` (${t("completeness.actorsUnknown.label")}: ${t(`completeness.actorsUnknown.${marks.actors_unknown}`)})`
              : ""}
          </List.Item>
        ))}
      </List>
    </Stack>
  );
}

/** 海报角标; 没有缺项时不渲染. */
export function CompletenessOverlayChip({ marks }: { marks: CompletenessMarks }) {
  const badge = useBadge(marks);
  if (badge === null) return null;
  return (
    <OverlayChip title={<MissingList marks={marks} />}>
      <badge.Icon size={12} color={`var(--mantine-color-${badge.color}-4)`} />
      <OverlayChipLabel>{badge.label}</OverlayChipLabel>
    </OverlayChip>
  );
}

/** 列表行内的缺项标记. */
export function CompletenessBadge({ marks }: { marks: CompletenessMarks }) {
  const badge = useBadge(marks);
  if (badge === null) return null;
  return (
    <Tooltip label={<MissingList marks={marks} />} multiline>
      <Badge
        size="xs"
        color={badge.color}
        variant="light"
        leftSection={<badge.Icon size={10} />}
        style={{ flexShrink: 0 }}
      >
        {badge.label}
      </Badge>
    </Tooltip>
  );
}
