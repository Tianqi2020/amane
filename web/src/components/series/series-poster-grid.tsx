// (fork) 系列补全总览的海报墙: 每个清单一张卡, 图取代表作候选里第一张横版图 (见 ``SeriesCatalogSummary.covers``).
import { AspectRatio, Box, Card, SimpleGrid, Stack, Text } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { SeriesCatalogItem } from "@/client/types.gen";
import { CoverMosaic, MOSAIC_SIZE } from "@/components/media/cover-mosaic";
import { SeriesCounts } from "@/components/series/series-counts";
import { SERIES_COVER_RATIO, SeriesWorkCover } from "@/components/series/series-work-cover";
import { useSeriesMosaic } from "@/hooks/use-series-mosaic";
import { useFromHere } from "@/lib/origin";
import { toneColor } from "@/lib/ui-colors";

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
  const mosaic = useSeriesMosaic();
  return (
    <SimpleGrid cols={{ base: 1, xs: 2, sm: 3, lg: 4, xl: 5 }} spacing="md" verticalSpacing="md">
      {items.map((item) => {
        const name = item.series.map((s) => s.name).join(" / ") || item.name;
        // 片库里有这个系列的影片时用最新发行的 (满 4 部可拼 2x2), 没有才用清单的代表作候选.
        const latest = item.latest_covers ?? [];
        // 代表作候选接在后面当备用图: 头一张加载失败时不至于只剩占位.
        const candidates = item.covers ?? [];
        const [cover, ...alternates] = latest.length > 0 ? [latest[0], ...candidates] : candidates;
        const tiles = latest.flatMap((work) => work.library_cover_url ?? []);
        return (
          <Card key={item.id} withBorder padding="xs" radius="md">
            <Card.Section>
              <PosterLink item={item} tab={tab}>
                {mosaic && tiles.length >= MOSAIC_SIZE ? (
                  <AspectRatio ratio={SERIES_COVER_RATIO}>
                    <CoverMosaic urls={tiles} label={name} />
                  </AspectRatio>
                ) : cover ? (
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
                <Text size="xs" c={toneColor("danger")} lineClamp={2}>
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
