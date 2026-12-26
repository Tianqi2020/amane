/** (fork) 设置 › 系统 › 依赖项: 外部程序的状态与操作、设置、日志. 登记的程序见 src/amane/dependencies/registry.py. */
import { Stack, Tabs } from "@mantine/core";
import { getRouteApi } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list";
import { DependencyLog } from "./dependency-log";
import { DependencyStatus } from "./dependency-status";
import { DependencyUpdatesBadge } from "./dependency-updates-badge";

const route = getRouteApi("/settings");
const TABS = ["status", "settings", "log"] as const;
type Tab = (typeof TABS)[number];

function isTab(value: string | null): value is Tab {
  return TABS.some((tab) => tab === value);
}

export function DependencyPage({ settings }: { settings: ReactNode }) {
  const { t } = useTranslation("dependencies");
  const { tab, block, item } = route.useSearch();
  const navigate = route.useNavigate();
  // 带块锚点的链接指向某一项设置.
  const current: Tab = tab ?? (block ? "settings" : "status");
  const open = (next: Tab, name?: string) =>
    void navigate({ search: { section: "dependencies", tab: next, item: name }, replace: true });

  return (
    <Tabs
      value={current}
      onChange={(value) => isTab(value) && open(value)}
      keepMounted={false}
      // (fork) 藏起来的设置页签里副作用要继续跑, 否则没保存时的离开提醒不在.
      keepMountedMode="display-none"
    >
      <ScrollTabsList mb="md">
        {TABS.map((value) => (
          <Tabs.Tab
            key={value}
            value={value}
            rightSection={value === "status" ? <DependencyUpdatesBadge /> : undefined}
          >
            {t(`tabs.${value}`)}
          </Tabs.Tab>
        ))}
      </ScrollTabsList>
      <Tabs.Panel value="status">
        <DependencyStatus onOpenLog={(name) => open("log", name)} />
      </Tabs.Panel>
      {/* 切到别的页签时不卸载, 没保存的内容还在. */}
      <Tabs.Panel value="settings" keepMounted>
        <Stack gap="md">{settings}</Stack>
      </Tabs.Panel>
      <Tabs.Panel value="log">
        <DependencyLog name={item} onSelect={(name) => open("log", name)} />
      </Tabs.Panel>
    </Tabs>
  );
}
