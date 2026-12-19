import { Button, Group, Input, Stack, TextInput } from "@mantine/core";
import { useDebouncedCallback } from "@mantine/hooks";
import { IconFilterOff, IconSearch } from "@tabler/icons-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { EnumToggle } from "@/components/common/enum-toggle";
import { TriStateSegment } from "@/components/common/tri-state-segment";
import type { SeriesCatalogListResponse } from "@/client/types.gen";
import {
  SERIES_GAPS,
  SERIES_KINDS,
  type SeriesGap,
  type SeriesListFilter,
} from "@/lib/series-list-filter";

/**
 * 系列补全「总览」与「订阅」共用的筛选条: 搜索 + 种类多选 (每项带数) + 缺口 / 订阅 / 新片 / 刷新出错.
 * 两个页签都用它, 控件与位置一致; 条件存在地址里 (`useSeriesListFilter`).
 */
export function SeriesFilterBar({
  filter,
  kindCounts,
}: {
  filter: SeriesListFilter;
  kindCounts: SeriesCatalogListResponse["kind_counts"] | undefined;
}) {
  const { t } = useTranslation("seriesGaps");
  // 输入框先改本地值, 停手 300ms 再写进地址 (每次写地址都会重新查询).
  const [text, setText] = useState(filter.q);
  const [syncedQ, setSyncedQ] = useState(filter.q);
  if (syncedQ !== filter.q) {
    // 地址里的搜索词变了 (清空筛选、返回上一页): 输入框跟着变.
    setSyncedQ(filter.q);
    setText(filter.q);
  }
  const commit = useDebouncedCallback((value: string) => filter.setQuery(value), 300);
  return (
    <Stack gap="xs">
      <Group gap="sm" wrap="wrap" align="flex-end">
        <TextInput
          aria-label={t("filters.search")}
          placeholder={t("filters.search")}
          leftSection={<IconSearch size={14} />}
          value={text}
          onChange={(event) => {
            setText(event.currentTarget.value);
            commit(event.currentTarget.value);
          }}
          size="sm"
          w={320}
          maw="100%"
        />
        {filter.active && (
          <Button
            size="compact-sm"
            variant="subtle"
            color="gray"
            leftSection={<IconFilterOff size={14} />}
            onClick={filter.clear}
          >
            {t("filters.clear")}
          </Button>
        )}
      </Group>
      <Input.Wrapper label={t("filters.kinds")} size="sm" maw="100%">
        <EnumToggle
          multiple
          ariaLabel={t("filters.kinds")}
          options={SERIES_KINDS}
          value={filter.kinds}
          onChange={filter.setKinds}
          getLabel={(kind) =>
            kindCounts === undefined
              ? t(`kind.${kind}`)
              : `${t(`kind.${kind}`)} ${kindCounts[kind] ?? 0}`
          }
        />
      </Input.Wrapper>
      <Group gap="md" wrap="wrap" align="flex-end">
        <Input.Wrapper label={t("filters.gap")} size="sm" maw="100%">
          <EnumToggle<"any" | SeriesGap>
            ariaLabel={t("filters.gap")}
            options={["any", ...SERIES_GAPS]}
            value={filter.gap ?? "any"}
            onChange={(value) => filter.setGap(value === "any" ? undefined : value)}
            getLabel={(value) => t(`filters.gapOptions.${value}`)}
          />
        </Input.Wrapper>
        <TriStateSegment
          label={t("filters.subscribed")}
          value={filter.sub}
          anyLabel={t("filters.any")}
          yesLabel={t("filters.subscribedYes")}
          noLabel={t("filters.subscribedNo")}
          onChange={filter.setSub}
        />
        <TriStateSegment
          label={t("filters.hasNew")}
          value={filter.hasNew}
          anyLabel={t("filters.any")}
          yesLabel={t("filters.yes")}
          noLabel={t("filters.no")}
          onChange={filter.setHasNew}
        />
        <TriStateSegment
          label={t("filters.hasError")}
          value={filter.hasError}
          anyLabel={t("filters.any")}
          yesLabel={t("filters.yes")}
          noLabel={t("filters.no")}
          onChange={filter.setHasError}
        />
      </Group>
    </Stack>
  );
}
