import { Chip, Group, Input, Switch, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getCompletenessStatsOptions } from "@/client/@tanstack/react-query.gen";
import type { CompletenessItem } from "@/client/types.gen";
import { BrowseFilterSection } from "@/components/common/browse-filter-panel";
import { EnumToggle } from "@/components/common/enum-toggle";
import { COMPLETENESS_ITEMS } from "@/lib/exhaustive-maps";

export type CompletenessMode = "any" | "required" | "items";

const MODES = ["any", "required", "items"] as const satisfies readonly CompletenessMode[];

export type CompletenessFilter = {
  mode: CompletenessMode;
  items: CompletenessItem[];
  unscrapedOnly: boolean;
};

interface CompletenessFilterControlsProps {
  value: CompletenessFilter;
  onChange: (value: CompletenessFilter) => void;
  /** 面板未展开时不请求统计. */
  enabled: boolean;
}

/** 「信息完整度」筛选: 不限 / 缺必需项 / 缺指定项, 附全库每项缺多少部. */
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
    return `${t(`completeness.items.${item}`)} ${value.unscrapedOnly ? unscraped : entry.missing}`;
  }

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
        <Chip.Group
          multiple
          value={value.items}
          onChange={(items) =>
            onChange({
              ...value,
              items: COMPLETENESS_ITEMS.filter((item) => items.includes(item)),
            })
          }
        >
          <Group gap="xs">
            {COMPLETENESS_ITEMS.map((item) => (
              <Chip key={item} value={item} size="xs">
                {countLabel(item)}
              </Chip>
            ))}
          </Group>
        </Chip.Group>
      )}
      {value.mode === "required" && (
        <Text size="xs" c="dimmed">
          {t("completeness.requiredHint", {
            items: requiredItems.map(countLabel).join(" / "),
          })}
        </Text>
      )}
      {value.mode !== "any" && (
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
