import { Anchor } from "@mantine/core";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { FacetDetailView } from "@/components/media/facet-detail-view";
import { OriginOverrideContext, useCurrentOrigin } from "@/lib/origin";

/** `tab`: 返回系列补全时回到原来的标签页. */
const searchSchema = z.object({
  tab: z.enum(["overview", "subscriptions", "new"]).optional(),
});

export const Route = createFileRoute("/series-gaps_/$facetId")({
  validateSearch: searchSchema,
  component: SeriesGapDetailPage,
});

/** (fork) 系列补全里的系列详情: 内容与分类浏览的系列详情共用, 侧栏保持在「系列补全」, 返回带回标签页. */
function SeriesGapDetailPage() {
  const { facetId } = Route.useParams();
  const { tab } = Route.useSearch();
  const { t } = useTranslation("common");
  // (fork) 系列里的影片点进详情后, 面包屑回到本系列页.
  const here = useCurrentOrigin();
  return (
    <OriginOverrideContext.Provider value={here}>
      <FacetDetailView
        kind="series"
        facetId={facetId}
        breadcrumbs={[
          <Link key="gaps" to="/series-gaps" search={{ tab }} style={{ textDecoration: "none" }}>
            <Anchor component="span" size="sm">
              {t("nav.seriesGaps")}
            </Anchor>
          </Link>,
        ]}
      />
    </OriginOverrideContext.Provider>
  );
}
