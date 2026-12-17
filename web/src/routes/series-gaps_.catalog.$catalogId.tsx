import { Anchor, Stack } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { getSeriesCatalogOptions } from "@/client/@tanstack/react-query.gen";
import { EmptyState } from "@/components/common/empty-state";
import { PageHeader } from "@/components/common/page-header";
import { SeriesWorksSection } from "@/components/series/series-works-section";
import { OriginOverrideContext, useCurrentOrigin } from "@/lib/origin";

/** `tab`: 返回系列补全时回到原来的标签页. */
const searchSchema = z.object({
  tab: z.enum(["overview", "subscriptions", "new"]).optional(),
});

export const Route = createFileRoute("/series-gaps_/catalog/$catalogId")({
  validateSearch: searchSchema,
  component: SeriesGapCatalogPage,
});

/** (fork) 系列补全里没有本地系列关联的清单详情: 只有清单的作品区, 没有片库系列页的其它内容. */
function SeriesGapCatalogPage() {
  const { catalogId } = Route.useParams();
  const { tab } = Route.useSearch();
  const { t } = useTranslation(["common", "seriesGaps"]);
  // (fork) 清单里的影片点进详情后, 面包屑回到本清单页.
  const here = useCurrentOrigin();
  const id = Number(catalogId);
  const valid = Number.isInteger(id) && id > 0;
  const { data } = useQuery({
    ...getSeriesCatalogOptions({ path: { catalog_id: id } }),
    enabled: valid,
  });
  if (!valid) return <EmptyState message={t("seriesGaps:catalogPage.notFound")} />;
  return (
    <OriginOverrideContext.Provider value={here}>
      <Stack gap="md">
        <PageHeader
          breadcrumbs={[
            <Link key="gaps" to="/series-gaps" search={{ tab }} style={{ textDecoration: "none" }}>
              <Anchor component="span" size="sm">
                {t("common:nav.seriesGaps")}
              </Anchor>
            </Link>,
          ]}
          title={data?.catalog?.name ?? t("seriesGaps:catalogPage.title")}
        />
        <SeriesWorksSection catalogId={id} />
      </Stack>
    </OriginOverrideContext.Provider>
  );
}
