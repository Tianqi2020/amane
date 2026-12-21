// (fork) 「系统」: 日志、网络检测、数据管理、来源追溯合成一页四个分页; 分页进地址 `/system?tab=logs|network|data|lineage`.
// 旧地址 /logs /network /data /lineage 各自重定向到这里 (见对应路由文件). 来源追溯的查询条件也在地址里,
// 参数定义取自 `components/lineage/lineage-panel.tsx`; 切换分页只保留 tab, 其余参数随之清掉.
import { Stack } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { PageHeader } from "@/components/common/page-header";
import { EnumToggle } from "@/components/common/enum-toggle";
import { DataUsagePanel } from "@/components/data-usage/data-usage-panel";
import { LineagePanel, lineageSearchSchema } from "@/components/lineage/lineage-panel";
import { LogsPage } from "@/components/log/logs-page";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import { NetworkCheckPage } from "@/components/network-check/network-check-page";

const SYSTEM_TABS = ["logs", "network", "data", "lineage"] as const;

const systemSearchSchema = lineageSearchSchema.extend({
  tab: z.enum(SYSTEM_TABS).catch("logs").default("logs"),
});

export const Route = createFileRoute("/system")({
  validateSearch: systemSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "logs" })] },
  component: SystemPage,
});

function SystemPage() {
  const { t } = useTranslation("common");
  const { tab, ...lineageSearch } = Route.useSearch();
  const navigate = Route.useNavigate();
  const labels = {
    logs: t("nav.logs"),
    network: t("nav.networkCheck"),
    data: t("nav.dataUsage"),
    lineage: t("nav.lineage"),
  } as const;
  const tabs = (
    <EnumToggle
      options={SYSTEM_TABS}
      value={tab}
      getLabel={(v) => labels[v]}
      onChange={(next) => void navigate({ search: { tab: next }, replace: true })}
    />
  );
  // (fork) 各分页共用一个页头 (标题「系统」固定) 与分页切换; 分页自己的操作在内容区顶部的工具栏行.
  // 一次只挂载当前分页: 网络检测进入即检测; 日志分页钉高, 日志表在内部滚动.
  return (
    <Stack
      gap="md"
      style={tab === "logs" ? { height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" } : undefined}
    >
      <div style={{ flexShrink: 0 }}>
        <PageHeader title={t("nav.system")} />
      </div>
      <div style={{ flexShrink: 0 }}>{tabs}</div>
      {tab === "network" ? (
        <NetworkCheckPage />
      ) : tab === "data" ? (
        <DataUsagePanel />
      ) : tab === "lineage" ? (
        <LineagePanel
          search={lineageSearch}
          onSearchChange={(q) => void navigate({ search: { ...q, tab }, replace: true })}
        />
      ) : (
        <LogsPage />
      )}
    </Stack>
  );
}
