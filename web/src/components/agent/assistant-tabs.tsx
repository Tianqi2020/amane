// (fork) 「助理」的两个页签: 对话 / 查询预设. 两页各有自己的地址; 其中一个在设置里隐藏时不需要页签.
import { Tabs } from "@mantine/core";
import { IconBookmark, IconMessageChatbot } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { useFeatureVisible } from "@/lib/feature-visibility";

const TABS = [
  { to: "/", labelKey: "agent:tabs.chat", Icon: IconMessageChatbot },
  { to: "/saved-queries", labelKey: "common:nav.savedQueries", Icon: IconBookmark },
] as const;

export function AssistantTabs({ active }: { active: (typeof TABS)[number]["to"] }) {
  const { t } = useTranslation(["agent", "common"]);
  const chat = useFeatureVisible("agent");
  const presets = useFeatureVisible("saved_queries");
  if (!chat || !presets) return null;
  return (
    <Tabs
      value={active}
      variant="pills"
      activateTabWithKeyboard={false}
      style={{ flexShrink: 0, minWidth: 0 }}
    >
      <ScrollTabsList aria-label={t("agent:tabs.label")}>
        {TABS.map(({ to, labelKey, Icon }) => (
          <Tabs.Tab
            key={to}
            value={to}
            leftSection={<Icon size={16} stroke={1.5} />}
            renderRoot={(props) => <Link to={to} {...props} />}
          >
            {t(labelKey)}
          </Tabs.Tab>
        ))}
      </ScrollTabsList>
    </Tabs>
  );
}
