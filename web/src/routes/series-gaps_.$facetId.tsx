import { Anchor } from "@mantine/core";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { getFacetOptions } from "@/client/@tanstack/react-query.gen";
import { FacetDetailView } from "@/components/media/facet-detail-view";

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
  const { t } = useTranslation(["common", "seriesGaps"]);
  const id = Number(facetId);
  const { data: facet } = useQuery({
    ...getFacetOptions({ path: { kind: "series", facet_id: id } }),
    enabled: Number.isInteger(id) && id > 0,
  });
  return (
    <FacetDetailView
      kind="series"
      facetId={facetId}
      breadcrumbs={[
        <Link key="gaps" to="/series-gaps" search={{ tab }} style={{ textDecoration: "none" }}>
          <Anchor component="span" size="sm">
            {t("common:nav.seriesGaps")}
          </Anchor>
        </Link>,
        <Anchor key="name" component="span" size="sm" c="dimmed" underline="never">
          {facet?.name ?? `#${facetId}`}
        </Anchor>,
      ]}
    />
  );
}
