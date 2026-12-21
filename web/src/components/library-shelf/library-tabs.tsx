// (fork) 片库页签: 影片 / 系列. 两个页签共用收藏按钮与视图切换, 换页签时清掉搜索词 (两边搜的不是同一种东西).
import { Tabs } from "@mantine/core";
import { IconMovie } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { FACET_KIND_ICON } from "@/lib/facets";

type LibraryTab = "movies" | "series";

export function LibraryTabs({ active }: { active: LibraryTab }) {
  const { t } = useTranslation("metadata");
  const tabs = [
    { value: "movies", label: t("libraryShelf.tabs.movies"), Icon: IconMovie },
    { value: "series", label: t("libraryShelf.tabs.series"), Icon: FACET_KIND_ICON.series },
  ] as const;
  return (
    <Tabs value={active} variant="pills" activateTabWithKeyboard={false}>
      <ScrollTabsList aria-label={t("libraryShelf.tabs.label")}>
        {tabs.map(({ value, label, Icon }) => (
          <Tabs.Tab
            key={value}
            value={value}
            leftSection={<Icon size={16} stroke={1.5} />}
            renderRoot={(props) => (
              <Link
                from="/meta/"
                to="/meta"
                search={(prev) => ({
                  ...prev,
                  tab: value === "series" ? "series" : undefined,
                  q: undefined,
                  semantic: undefined,
                  kind: undefined,
                  page: 1,
                })}
                {...props}
              />
            )}
          >
            {label}
          </Tabs.Tab>
        ))}
      </ScrollTabsList>
    </Tabs>
  );
}
