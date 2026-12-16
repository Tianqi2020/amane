// (fork) 「系统」: 日志、网络检测、数据管理合成一页三个分页; 分页进地址 `/system?tab=logs|network|data`.
// 旧地址 /logs /network /data 各自重定向到这里 (见对应路由文件).
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { EnumToggle } from "@/components/common/enum-toggle";
import { DataUsagePanel } from "@/components/data-usage/data-usage-panel";
import { LogsPage } from "@/components/log/logs-page";
import { NetworkCheckPage } from "@/components/network-check/network-check-page";

const SYSTEM_TABS = ["logs", "network", "data"] as const;

const systemSearchSchema = z.object({
  tab: z.enum(SYSTEM_TABS).catch("logs").default("logs"),
});

export const Route = createFileRoute("/system")({
  validateSearch: systemSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "logs" })] },
  component: SystemPage,
});

function SystemPage() {
  const { t } = useTranslation("common");
  const { tab } = Route.useSearch();
  const navigate = Route.useNavigate();
  const labels = {
    logs: t("nav.logs"),
    network: t("nav.networkCheck"),
    data: t("nav.dataUsage"),
  } as const;
  const tabs = (
    <EnumToggle
      options={SYSTEM_TABS}
      value={tab}
      getLabel={(v) => labels[v]}
      onChange={(next) => void navigate({ search: { tab: next }, replace: true })}
    />
  );
  // 一次只挂载当前分页: 网络检测进入即检测, 日志页钉高.
  if (tab === "network") return <NetworkCheckPage tabs={tabs} />;
  if (tab === "data") return <DataUsagePanel tabs={tabs} />;
  return <LogsPage tabs={tabs} />;
}
