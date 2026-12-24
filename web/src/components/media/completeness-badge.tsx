import { Badge, List, Stack, Text, Tooltip } from "@mantine/core";
import { IconAlertTriangle, IconMinus } from "@tabler/icons-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import type { CompletenessItem, MetadataListItem } from "@/client/types.gen";

type CompletenessMarks = Pick<
  MetadataListItem,
  "missing" | "missing_source_none" | "actors_unknown"
>;

/** 角标内容: 还可能补上的缺项数; 缺的全是来源没有的只标「来源没有」; 不缺返回 null. */
function badgeOf(marks: CompletenessMarks, t: TFunction<"metadata">) {
  const missing = marks.missing?.length ?? 0;
  const count = missing - (marks.missing_source_none?.length ?? 0);
  if (missing === 0) return null;
  return count > 0
    ? {
        id: "missing" as const,
        label: t("completeness.badge", { count }),
        color: "yellow",
        Icon: IconAlertTriangle,
      }
    : {
        id: "source_none" as const,
        label: t("completeness.sourceNone"),
        color: "gray",
        Icon: IconMinus,
      };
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

/** 海报上的标记; 没有缺项时为 null. */
export function completenessMark(marks: CompletenessMarks, t: TFunction<"metadata">) {
  const badge = badgeOf(marks, t);
  if (badge === null) return null;
  return { id: badge.id, content: { label: badge.label, title: <MissingList marks={marks} /> } };
}

/** 列表行内的缺项标记. */
export function CompletenessBadge({ marks }: { marks: CompletenessMarks }) {
  const { t } = useTranslation("metadata");
  const badge = badgeOf(marks, t);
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
