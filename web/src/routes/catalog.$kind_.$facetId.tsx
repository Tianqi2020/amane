import { createFileRoute } from "@tanstack/react-router";
import { FacetDetailView } from "@/components/media/facet-detail-view";

export const Route = createFileRoute("/catalog/$kind_/$facetId")({
  component: FacetDetailPage,
});

// (fork) 页面主体抽到 FacetDetailView, 系列补全的系列详情复用.
function FacetDetailPage() {
  const { kind, facetId } = Route.useParams();
  return <FacetDetailView kind={kind} facetId={facetId} />;
}
