import { Tabs } from "@mantine/core";
import { IconLayoutGrid } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { CATALOG_FACET_KINDS } from "@/lib/exhaustive-maps";
import { FACET_KIND_ICON } from "@/lib/facets";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";

const OVERVIEW = "overview";

/**
 * 分类页签: 最前面是「总览」, 后面是各个种类. 总览页与种类页共用, 一进「分类」就能直接切到任一种类.
 * 放不进一行时 (ScrollTabsList) 横向滚动, 不换行也不被相邻控件盖住.
 */
export function CatalogKindTabs({
  active,
  view,
}: {
  active: (typeof CATALOG_FACET_KINDS)[number] | "overview";
  /** 切换种类时沿用的视图 (词云 / 列表 / (fork) 海报). */
  view?: "cloud" | "list" | "grid";
}) {
  const { t } = useTranslation("metadata");

  return (
    <Tabs value={active} variant="pills" activateTabWithKeyboard={false}>
      <ScrollTabsList aria-label={t("browse.title")}>
        <Tabs.Tab
          value={OVERVIEW}
          leftSection={<IconLayoutGrid size={16} stroke={1.5} />}
          renderRoot={(props) => <Link to="/catalog" {...props} />}
        >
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
              renderRoot={(props) => (
                <Link
                  to="/catalog/$kind"
                  params={{ kind: k }}
                  search={{ view, page: 1 }}
                  {...props}
                />
              )}
            >
              {t(`browse.kinds.${k}`)}
            </Tabs.Tab>
          );
        })}
      </ScrollTabsList>
    </Tabs>
  );
}
