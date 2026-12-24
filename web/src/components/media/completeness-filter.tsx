import { Input, Switch, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getCompletenessStatsOptions } from "@/client/@tanstack/react-query.gen";
import type { CompletenessItem } from "@/client/types.gen";
import { BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { EnumToggle } from "@/components/common/enum-toggle";
import { COMPLETENESS_ITEMS } from "@/lib/exhaustive-maps";

export type CompletenessMode = "any" | "required" | "sourceNone" | "items";

const MODES = [
  "any",
  "required",
  "sourceNone",
  "items",
] as const satisfies readonly CompletenessMode[];

export type CompletenessFilter = {
  mode: CompletenessMode;
  items: CompletenessItem[];
  /** 只对「缺指定项」有效. */
  unscrapedOnly: boolean;
};

interface CompletenessFilterControlsProps {
  value: CompletenessFilter;
  onChange: (value: CompletenessFilter) => void;
  /** 面板未展开时不请求统计. */
  enabled: boolean;
}

/** 「信息完整度」筛选: 不限 / 缺必需项 (不含来源没有的) / 必需项来源没有 / 缺指定项, 附全库每项缺多少部. */
export function CompletenessFilterControls({
  value,
  onChange,
  enabled,
}: CompletenessFilterControlsProps) {
  const { t } = useTranslation("metadata");
  const { data } = useQuery({ ...getCompletenessStatsOptions(), enabled });
  const statsByItem = new Map((data?.items ?? []).map((entry) => [entry.item, entry]));
  const requiredItems = COMPLETENESS_ITEMS.filter((item) => statsByItem.get(item)?.required);

  function countLabel(item: CompletenessItem): string {
    const entry = statsByItem.get(item);
    if (entry == null) return t(`completeness.items.${item}`);
    const unscraped = entry.missing - entry.source_none;
    const count = {
      any: entry.missing,
      required: unscraped,
      sourceNone: entry.source_none,
      items: value.unscrapedOnly ? unscraped : entry.missing,
    }[value.mode];
    return `${t(`completeness.items.${item}`)} ${count}`;
  }
  const requiredCounts = requiredItems.map(countLabel).join(" / ");

  return (
    <BrowseFilterSection label={t("completeness.section")} icon={<IconAlertTriangle size={16} />}>
      <Input.Wrapper label={t("completeness.mode")} size="sm" maw="100%">
        <EnumToggle<CompletenessMode>
          ariaLabel={t("completeness.mode")}
          options={MODES}
          value={value.mode}
          getLabel={(mode) => t(`completeness.modes.${mode}`)}
          onChange={(mode) => onChange({ ...value, mode })}
        />
      </Input.Wrapper>
      {value.mode === "items" && (
        <EnumToggle<CompletenessItem>
          multiple
          ariaLabel={t("completeness.section")}
          options={COMPLETENESS_ITEMS}
          value={value.items}
          getLabel={countLabel}
          onChange={(items) =>
            onChange({
              ...value,
              items: COMPLETENESS_ITEMS.filter((item) => items.includes(item)),
            })
          }
        />
      )}
      {value.mode === "required" && (
        <Text size="xs" c="dimmed">
          {t("completeness.hints.required", { items: requiredCounts })}
        </Text>
      )}
      {value.mode === "sourceNone" && (
        <Text size="xs" c="dimmed">
          {t("completeness.hints.sourceNone", { items: requiredCounts })}
        </Text>
      )}
      {value.mode === "items" && (
        <Switch
          size="sm"
          label={t("completeness.unscrapedOnly")}
          description={t("completeness.unscrapedOnlyHint")}
          checked={value.unscrapedOnly}
          onChange={(event) => onChange({ ...value, unscrapedOnly: event.currentTarget.checked })}
        />
      )}
      {data != null && (
        <Text size="xs" c="dimmed">
          {t("completeness.statsScope", { total: data.total })}
        </Text>
      )}
    </BrowseFilterSection>
  );
}
