// (fork) 「日志与数据」: 运行日志与程序自己存的东西都在这一页, 分页进地址 `/data?tab=logs|usage|trash|history|lineage|recompute`.
// 侧栏进来先看日志 (app-shell.tsx); 地址不带 tab 时仍是「占用与清理」, 旧链接照旧.
// 旧地址 /logs、/lineage 与 `/system?tab=logs|data|lineage` 由 lib/moved-pages.ts 转到这里.
// 来源追溯的查询条件也在地址里, 参数定义取自 components/lineage/lineage-panel.tsx; 切换分页只保留 tab.
import { Box, Stack } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { EnumToggle } from "@/components/common/enum-toggle";
import { PageHeader } from "@/components/common/page-header";
import { DataUsagePanel } from "@/components/data-usage/data-usage-panel";
import { TRASH_VIEWS, TrashPanel } from "@/components/data-usage/trash-panel";
import { APP_SHELL_MAIN_HEIGHT } from "@/components/layout/app-shell-metrics";
import { OPERATOR_FILTERS, OperationLogPanel } from "@/components/undo/operation-log-panel";
import { LogsPage } from "@/components/log/logs-page";
import { CastChangesPanel } from "@/components/lineage/cast-changes-table";
import { LineagePanel, lineageSearchSchema } from "@/components/lineage/lineage-panel";
import { RecomputePanel } from "@/components/lineage/recompute-panel";
import { AutoReverts } from "@/components/undo/auto-reverts";
import { UNDO_STATES, UndoRecordsPanel } from "@/components/undo/undo-records-panel";

const DATA_TABS = ["logs", "usage", "trash", "history", "lineage", "recompute"] as const;
const HISTORY_VIEWS = ["records", "operations", "cast"] as const;

const dataSearchSchema = lineageSearchSchema.extend({
  tab: z.enum(DATA_TABS).catch("usage").default("usage"),
  /** 回收站分页: 哪个媒体库 (缺省第一个) 与看哪一类. */
  library: z.coerce.number().int().positive().optional().catch(undefined),
  trash: z.enum(TRASH_VIEWS).optional().catch(undefined),
  /** 修改记录分页: 搜索词、状态、页码. */
  q: z.string().optional().catch(undefined),
  state: z.enum(UNDO_STATES).optional().catch(undefined),
  /** 修改记录分页里看哪一种记录 (缺省改动记录); 写请求记录的操作者筛选与日期范围. */
  view: z.enum(HISTORY_VIEWS).optional().catch(undefined),
  by: z.enum(OPERATOR_FILTERS).optional().catch(undefined),
  from: z.string().optional().catch(undefined),
  to: z.string().optional().catch(undefined),
  /** (fork) 修改记录分页「演员表改动」的筛选: 原因码、可信度、只看对不上信号的. */
  reason: z.string().optional().catch(undefined),
  certainty: z.enum(["recorded", "reconstructed", "unknown"]).optional().catch(undefined),
  unexplained: z.coerce.number().int().optional().catch(undefined),
  page: z.coerce.number().int().positive().optional().catch(undefined),
});

export const Route = createFileRoute("/data")({
  validateSearch: dataSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "usage" })] },
  component: DataPage,
});

function DataPage() {
  const { t } = useTranslation("common");
  // q / state / page 归修改记录分页 (它自己读地址), 这里只是不让它们混进来源追溯的条件.
  const {
    tab,
    library,
    trash,
    view,
    q: _q,
    state: _s,
    page: _p,
    by: _by,
    from: _from,
    to: _to,
    reason: _reason,
    certainty: _certainty,
    unexplained: _unexplained,
    ...lineageSearch
  } = Route.useSearch();
  const { t: tUndo } = useTranslation("undo");
  const navigate = Route.useNavigate();
  const labels = {
    logs: t("nav.logs"),
    usage: t("nav.dataUsage"),
    trash: t("nav.trash"),
    history: t("nav.history"),
    lineage: t("nav.lineage"),
    recompute: t("nav.recompute"),
  } as const;
  return (
    // 日志分页钉高, 日志表在内部滚动.
    <Stack
      gap="md"
      style={tab === "logs" ? { height: APP_SHELL_MAIN_HEIGHT, overflow: "hidden" } : undefined}
    >
      <Box style={{ flexShrink: 0 }}>
        <PageHeader title={t("nav.logsAndData")} description={t("pages.data")} />
      </Box>
      <Box style={{ flexShrink: 0 }}>
        <EnumToggle
          options={DATA_TABS}
          value={tab}
          getLabel={(v) => labels[v]}
          onChange={(next) => void navigate({ search: { tab: next }, replace: true })}
        />
      </Box>
      {tab === "logs" ? (
        <LogsPage />
      ) : tab === "trash" ? (
        <TrashPanel
          libraryId={library}
          view={trash ?? "images"}
          onChange={(next) =>
            void navigate({
              search: {
                tab,
                library: next.libraryId,
                trash: next.view === "images" ? undefined : next.view,
              },
              replace: true,
            })
          }
        />
      ) : tab === "history" ? (
        <Stack gap="md">
          <EnumToggle
            options={HISTORY_VIEWS}
            value={view ?? "records"}
            getLabel={(v) => tUndo(`views.${v}`)}
            onChange={(next) =>
              void navigate({
                search: { tab, view: next === "records" ? undefined : next },
                replace: true,
              })
            }
          />
          {view === "operations" ? (
            <OperationLogPanel />
          ) : view === "cast" ? (
            <CastChangesPanel />
          ) : (
            <UndoRecordsPanel end={<AutoReverts />} />
          )}
        </Stack>
      ) : tab === "lineage" ? (
        <LineagePanel
          search={lineageSearch}
          onSearchChange={(q) => void navigate({ search: { ...q, tab }, replace: true })}
        />
      ) : tab === "recompute" ? (
        <RecomputePanel />
      ) : (
        <DataUsagePanel />
      )}
    </Stack>
  );
}
