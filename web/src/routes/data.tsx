// (fork) 「数据」: 程序自己存的东西都在这一页, 四个分页进地址 `/data?tab=usage|trash|lineage|recompute`.
// 旧地址 /lineage 与 `/system?tab=data|lineage` 由 lib/moved-pages.ts 转到这里.
// 来源追溯的查询条件也在地址里, 参数定义取自 components/lineage/lineage-panel.tsx; 切换分页只保留 tab.
import { Stack } from "@mantine/core";
import { createFileRoute, stripSearchParams } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { EnumToggle } from "@/components/common/enum-toggle";
import { PageHeader } from "@/components/common/page-header";
import { DataUsagePanel } from "@/components/data-usage/data-usage-panel";
import { TRASH_VIEWS, TrashPanel } from "@/components/data-usage/trash-panel";
import { LineagePanel, lineageSearchSchema } from "@/components/lineage/lineage-panel";
import { RecomputePanel } from "@/components/lineage/recompute-panel";

const DATA_TABS = ["usage", "trash", "lineage", "recompute"] as const;

const dataSearchSchema = lineageSearchSchema.extend({
  tab: z.enum(DATA_TABS).catch("usage").default("usage"),
  /** 回收站分页: 哪个媒体库 (缺省第一个) 与看哪一类. */
  library: z.coerce.number().int().positive().optional().catch(undefined),
  trash: z.enum(TRASH_VIEWS).optional().catch(undefined),
});

export const Route = createFileRoute("/data")({
  validateSearch: dataSearchSchema,
  search: { middlewares: [stripSearchParams({ tab: "usage" })] },
  component: DataPage,
});

function DataPage() {
  const { t } = useTranslation("common");
  const { tab, library, trash, ...lineageSearch } = Route.useSearch();
  const navigate = Route.useNavigate();
  const labels = {
    usage: t("nav.dataUsage"),
    trash: t("nav.trash"),
    lineage: t("nav.lineage"),
    recompute: t("nav.recompute"),
  } as const;
  return (
    <Stack gap="md">
      <PageHeader title={t("nav.data")} description={t("pages.data")} />
      <EnumToggle
        options={DATA_TABS}
        value={tab}
        getLabel={(v) => labels[v]}
        onChange={(next) => void navigate({ search: { tab: next }, replace: true })}
      />
      {tab === "trash" ? (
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
