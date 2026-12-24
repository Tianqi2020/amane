// (fork) 片库页签: 影片 / 系列 / 系列补全. 前两个是同一页, 共用收藏按钮与视图切换, 换页签时清掉搜索词 (两边搜的不是同一种东西);
// 系列补全有自己的地址, 从那里回来时照进片库的规则补上次的筛选与排序.
import { Tabs } from "@mantine/core";
import { IconBooks, IconMovie } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { FACET_KIND_ICON } from "@/lib/facets";
import { enterView } from "@/lib/last-view";

type LibraryTab = "movies" | "series" | "gaps";

export function LibraryTabs({ active }: { active: LibraryTab }) {
  const { t } = useTranslation(["metadata", "common"]);
  const tabs = [
    { value: "movies", label: t("metadata:libraryShelf.tabs.movies"), Icon: IconMovie },
    {
      value: "series",
      label: t("metadata:libraryShelf.tabs.series"),
      Icon: FACET_KIND_ICON.series,
    },
    { value: "gaps", label: t("common:nav.seriesGaps"), Icon: IconBooks },
  ] as const;
  return (
    <Tabs value={active} variant="pills" activateTabWithKeyboard={false}>
      <ScrollTabsList aria-label={t("metadata:libraryShelf.tabs.label")}>
        {tabs.map(({ value, label, Icon }) => (
          <Tabs.Tab
            key={value}
            value={value}
            leftSection={<Icon size={16} stroke={1.5} />}
            renderRoot={(props) => {
              const tab = value === "series" ? "series" : undefined;
              if (value === "gaps") return <Link to="/series-gaps" {...props} />;
              return active === "gaps" ? (
                <Link
                  to="/meta"
                  search={{ ...enterView("/meta"), tab }}
                  state={{ lastView: "filled" }}
                  {...props}
                />
              ) : (
                <Link
                  from="/meta/"
                  to="/meta"
                  search={(prev) => ({
                    ...prev,
                    tab,
                    q: undefined,
                    semantic: undefined,
                    kind: undefined,
                    page: 1,
                  })}
                  {...props}
                />
              );
            }}
          >
            {label}
          </Tabs.Tab>
        ))}
      </ScrollTabsList>
    </Tabs>
  );
}
