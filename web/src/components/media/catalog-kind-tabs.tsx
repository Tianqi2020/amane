import { Tabs } from "@mantine/core";
import { IconLayoutGrid } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { isOneOf } from "@/lib/exhaustive";
import { CATALOG_FACET_KINDS } from "@/lib/exhaustive-maps";
import { FACET_KIND_ICON } from "@/lib/facets";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";

const OVERVIEW = "overview";

/**
 * 分类页签: 最前面是「总览」, 后面是各个种类. 总览页与种类页共用, 一进「分类」就能直接切到任一种类.
 * 窄屏放不进一行时改为横向滚动, 不换行也不隐藏.
 */
export function CatalogKindTabs({
  active,
  view,
}: {
  active: (typeof CATALOG_FACET_KINDS)[number] | "overview";
  /** 切换种类时沿用的视图 (词云 / 列表). */
  view?: "cloud" | "list";
}) {
  const { t } = useTranslation("metadata");
  const navigate = useNavigate();
  const narrow = useNarrowViewport("md");

  function handleChange(value: string | null) {
    if (value == null || value === active) return;
    if (value === OVERVIEW) {
      void navigate({ to: "/catalog" });
      return;
    }
    if (!isOneOf(CATALOG_FACET_KINDS, value)) return;
    void navigate({
      to: "/catalog/$kind",
      params: { kind: value },
      search: { view, page: 1 },
    });
  }

  return (
    <Tabs value={active} onChange={handleChange} variant="pills">
      <Tabs.List
        style={
          narrow
            ? { flexWrap: "nowrap", overflowX: "auto", paddingBottom: 4 }
            : { flexWrap: "wrap" }
        }
      >
        <Tabs.Tab value={OVERVIEW} leftSection={<IconLayoutGrid size={16} stroke={1.5} />}>
          {t("browse.overview")}
        </Tabs.Tab>
        {CATALOG_FACET_KINDS.map((k) => {
          const Icon = FACET_KIND_ICON[k];
          return (
            <Tabs.Tab
              key={k}
              value={k}
              leftSection={<Icon size={16} stroke={1.5} />}
              style={{ flexShrink: 0 }}
            >
              {t(`browse.kinds.${k}`)}
            </Tabs.Tab>
          );
        })}
      </Tabs.List>
    </Tabs>
  );
}
