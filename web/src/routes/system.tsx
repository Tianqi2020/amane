// (fork) 「系统」: 两个分页, 进地址 `/system?tab=network|logs`.
// 连接与网络 = 登录与连接 (各站、密钥、本机服务现在能不能用) + 网络检测 (各来源连不连得上); 日志 = 原日志页.
// 旧地址 /logs /network 与 `/settings?section=connections` 由 lib/moved-pages.ts 转到这里.
import { Stack } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { EnumToggle } from "@/components/common/enum-toggle";
import { PageHeader } from "@/components/common/page-header";
import { ConnectionsPage } from "@/components/connections/connections-page";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import { LogsPage } from "@/components/log/logs-page";
import { NetworkCheckPage } from "@/components/network-check/network-check-page";

const SYSTEM_TABS = ["network", "logs"] as const;
/** 搬去「数据」页的两个旧分页: 这里得认得, 否则校验先把它改成默认分页, 根路由的跳转表就看不到旧地址了. */
const MOVED_TABS = ["data", "lineage"] as const;

const systemSearchSchema = z.object({
  tab: z
    .enum([...SYSTEM_TABS, ...MOVED_TABS])
    .catch("network")
    .default("network"),
});

export const Route = createFileRoute("/system")({
  validateSearch: systemSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "network" })] },
  component: SystemPage,
});

function SystemPage() {
  const { t } = useTranslation("common");
  const tab = Route.useSearch().tab === "logs" ? "logs" : "network";
  const navigate = Route.useNavigate();
  const labels = { network: t("nav.connections"), logs: t("nav.logs") } as const;
  // 各分页共用一个页头 (标题固定) 与分页切换; 分页自己的操作在内容区顶部的工具栏行.
  // 一次只挂载当前分页; 日志分页钉高, 日志表在内部滚动.
  return (
    <Stack
      gap="md"
      style={tab === "logs" ? { height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" } : undefined}
    >
      <div style={{ flexShrink: 0 }}>
        <PageHeader title={t("nav.system")} description={t("pages.system")} />
      </div>
      <div style={{ flexShrink: 0 }}>
        <EnumToggle
          options={SYSTEM_TABS}
          value={tab}
          getLabel={(v) => labels[v]}
          onChange={(next) => void navigate({ search: { tab: next }, replace: true })}
        />
      </div>
      {tab === "logs" ? (
        <LogsPage />
      ) : (
        <>
          <ConnectionsPage />
          <NetworkCheckPage />
        </>
      )}
    </Stack>
  );
}
