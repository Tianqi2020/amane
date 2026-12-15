import { createFileRoute } from "@tanstack/react-router";
import { z } from "zod";
import { FacetDetailView } from "@/components/media/facet-detail-view";
import { originSearchParam } from "@/lib/origin";

// (fork) 来处: 从别的功能页点进来时的站内地址, 面包屑第一节据此指回去.
const facetDetailSearchSchema = z.object({ from: originSearchParam });

export const Route = createFileRoute("/catalog/$kind_/$facetId")({
  validateSearch: facetDetailSearchSchema,
  component: FacetDetailPage,
});

// (fork) 页面主体抽到 FacetDetailView, 系列补全的系列详情复用.
function FacetDetailPage() {
  const { kind, facetId } = Route.useParams();
  const { from } = Route.useSearch();
  return <FacetDetailView kind={kind} facetId={facetId} from={from} />;
}
