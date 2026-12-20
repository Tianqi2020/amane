// (fork) 系列补全总览的海报墙: 每个清单一张卡, 图取代表作候选里第一张横版图 (见 ``SeriesCatalogSummary.covers``).
import { AspectRatio, Box, Card, SimpleGrid, Stack, Text } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { SeriesCatalogItem } from "@/client/types.gen";
import { SeriesCounts } from "@/components/series/series-counts";
import { SERIES_COVER_RATIO, SeriesWorkCover } from "@/components/series/series-work-cover";
import { useFromHere } from "@/lib/origin";

type SeriesTab = "overview" | "subscriptions" | "new";

function PosterLink({
  item,
  tab,
  children,
}: {
  item: SeriesCatalogItem;
  tab: SeriesTab;
  children: ReactNode;
}) {
  const here = useFromHere();
  const style = { textDecoration: "none", color: "inherit", display: "block" };
  const first = item.series[0];
  // 有本地系列就进系列详情 (与列表模式的第一个系列链接相同), 没有就按清单 id 进.
  return first ? (
    <Link
      to="/series-gaps/$facetId"
      params={{ facetId: String(first.id) }}
      search={{ tab, ...here }}
      style={style}
    >
      {children}
    </Link>
  ) : (
    <Link
      to="/series-gaps/catalog/$catalogId"
      params={{ catalogId: String(item.id) }}
      search={{ tab, ...here }}
      style={style}
    >
      {children}
    </Link>
  );
}

export function SeriesPosterGrid({ items, tab }: { items: SeriesCatalogItem[]; tab: SeriesTab }) {
  const { t } = useTranslation("seriesGaps");
  return (
    <SimpleGrid cols={{ base: 1, xs: 2, sm: 3, lg: 4, xl: 5 }} spacing="md" verticalSpacing="md">
      {items.map((item) => {
        const name = item.series.map((s) => s.name).join(" / ") || item.name;
        const [cover, ...alternates] = item.covers ?? [];
        return (
          <Card key={item.id} withBorder padding="xs" radius="md">
            <Card.Section>
              <PosterLink item={item} tab={tab}>
                {cover ? (
                  <SeriesWorkCover work={cover} alternates={alternates} readOnly />
                ) : (
                  <AspectRatio ratio={SERIES_COVER_RATIO}>
                    <Box bg="var(--mantine-color-default-hover)" style={{ display: "grid" }}>
                      <Text size="xs" c="dimmed" ta="center" style={{ placeSelf: "center" }}>
                        {t("posterNoCover")}
                      </Text>
                    </Box>
                  </AspectRatio>
                )}
              </PosterLink>
            </Card.Section>
            <Stack gap={6} mt="xs">
              <PosterLink item={item} tab={tab}>
                <Text size="sm" fw={500} lineClamp={2} title={name}>
                  {name}
                </Text>
              </PosterLink>
              <SeriesCounts counts={item.counts} />
              {item.error && (
                <Text size="xs" c="red" lineClamp={2}>
                  {t("section.refreshError", { reason: item.error })}
                </Text>
              )}
            </Stack>
          </Card>
        );
      })}
    </SimpleGrid>
  );
}
