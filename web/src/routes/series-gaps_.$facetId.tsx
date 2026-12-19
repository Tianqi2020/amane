import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { SeriesGapsCrumb } from "@/components/series/series-gaps-crumb";
import { FacetDetailView } from "@/components/media/facet-detail-view";
import { OriginOverrideContext, originSearchParam, useCurrentOrigin } from "@/lib/origin";

/** `tab`: 返回系列补全时回到原来的标签页. */
const searchSchema = z.object({
  tab: z.enum(["overview", "subscriptions", "new"]).optional(),
  /** 列表当时的地址 (含搜索 / 种类 / 页码): 返回时原样回去. */
  from: originSearchParam,
});

export const Route = createFileRoute("/series-gaps_/$facetId")({
  validateSearch: searchSchema,
  component: SeriesGapDetailPage,
});

/** (fork) 系列补全里的系列详情: 内容与分类浏览的系列详情共用, 侧栏保持在「系列补全」, 返回带回标签页. */
function SeriesGapDetailPage() {
  const { facetId } = Route.useParams();
  const { tab, from } = Route.useSearch();
  // (fork) 系列里的影片点进详情后, 面包屑回到本系列页.
  const here = useCurrentOrigin();
  return (
    <OriginOverrideContext.Provider value={here}>
      <FacetDetailView
        kind="series"
        facetId={facetId}
        breadcrumbs={[<SeriesGapsCrumb key="gaps" from={from} tab={tab} />]}
      />
    </OriginOverrideContext.Provider>
  );
}
