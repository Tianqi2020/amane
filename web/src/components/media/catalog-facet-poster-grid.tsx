// (fork) 分类浏览页的海报模式: 每个分类一张卡, 图是这个分类里最新发行、有海报的一部 (取法见后端
// `db/repos/facet_covers.py`), 栅格列数与片库海报墙一致. 只用来浏览, 批量动作留在列表模式.
import { AspectRatio, Box, Card, Center, SimpleGrid, Skeleton, Stack, Text } from "@mantine/core";
import { IconMovie } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { memo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { FacetCoverResponse, FacetKind, FacetResponse } from "@/client/types.gen";
import { CoverMarks } from "@/components/cover-marks/cover-marks";
import { CoverMosaic, MOSAIC_SIZE } from "@/components/media/cover-mosaic";
import { ProxyImage } from "@/components/media/proxy-image";
import { ShownName } from "@/components/localized-names/shown-name";
import { useSeriesMosaic } from "@/hooks/use-series-mosaic";
import { DEFAULT_POSTER_RATIO } from "@/lib/media/poster-image";
import { useSeriesCountText } from "@/lib/series-count";
import { proxyImageUrl } from "@/lib/utils";

// 与片库海报墙 (`poster-grid.tsx`) 同一套列数.
const GRID_COLS = { base: 2, xs: 3, sm: 3, md: 4, lg: 6, xl: 7 };

const FacetPosterCard = memo(function FacetPosterCard({
  facet,
  kind,
  cover,
  mosaic,
}: {
  facet: FacetResponse;
  kind: FacetKind;
  cover: FacetCoverResponse | undefined;
  /** 设置打开且是系列分类. */
  mosaic: boolean;
}) {
  const { t } = useTranslation("metadata");
  const [errored, setErrored] = useState(false);
  const countText = useSeriesCountText();
  const url = proxyImageUrl(cover?.poster_url);
  const tiles = mosaic ? (cover?.mosaic_urls ?? []) : [];
  return (
    <Link
      to="/catalog/$kind/$facetId"
      params={{ kind, facetId: String(facet.id) }}
      style={{ textDecoration: "none", color: "inherit", display: "block" }}
    >
      <Card padding={0} radius="md" withBorder style={{ overflow: "hidden" }}>
        <Box pos="relative">
          <AspectRatio ratio={DEFAULT_POSTER_RATIO}>
            {tiles.length >= MOSAIC_SIZE ? (
              <CoverMosaic urls={tiles} label={cover?.number} />
            ) : url && !errored ? (
              <ProxyImage
                src={url}
                alt={cover?.number}
                loading="lazy"
                referrerPolicy="no-referrer"
                style={{ display: "block" }}
                onError={() => setErrored(true)}
              />
            ) : (
              <Center bg="var(--mantine-color-default-hover)" h="100%">
                <IconMovie size={28} stroke={1.2} color="var(--mantine-color-dimmed)" />
              </Center>
            )}
          </AspectRatio>
          <CoverMarks
            surface="facet"
            marks={{
              favorite: facet.is_favorite && { label: t("favorite.filterYes") },
              films: {
                label: `${countText(facet.count, facet.series_owned, facet.series_total)}${
                  facet.inactive ? ` · ${t("browse.inactiveSeries")}` : ""
                }`,
              },
            }}
          />
        </Box>
        <Stack gap={0} p="xs">
          {/* 名字固定占两行: 同一行卡片等高. */}
          <Text size="sm" fw={600} lineClamp={2} style={{ minHeight: "2lh" }}>
            <ShownName kind={kind} name={facet.name} />
          </Text>
        </Stack>
      </Card>
    </Link>
  );
});

export function CatalogFacetPosterGrid({
  kind,
  items,
  covers,
  loading,
}: {
  kind: FacetKind;
  items: FacetResponse[];
  covers: FacetCoverResponse[] | null | undefined;
  loading: boolean;
}) {
  const { t } = useTranslation("common");
  const mosaicOn = useSeriesMosaic();
  if (loading) {
    return (
      <SimpleGrid cols={GRID_COLS} spacing="md">
        {Array.from({ length: 12 }, (_, i) => (
          <Stack key={i} gap={4}>
            <AspectRatio ratio={DEFAULT_POSTER_RATIO}>
              <Skeleton radius="md" />
            </AspectRatio>
            <Skeleton h={12} w="70%" />
          </Stack>
        ))}
      </SimpleGrid>
    );
  }
  if (items.length === 0) {
    return (
      <Text c="dimmed" size="sm" ta="center" py="xl">
        {t("status.empty")}
      </Text>
    );
  }
  const coverOf = new Map((covers ?? []).map((cover) => [cover.facet_id, cover]));
  return (
    <SimpleGrid cols={GRID_COLS} spacing="md">
      {items.map((facet) => (
        <FacetPosterCard
          key={facet.id}
          facet={facet}
          kind={kind}
          cover={coverOf.get(facet.id)}
          mosaic={kind === "series" && mosaicOn}
        />
      ))}
    </SimpleGrid>
  );
}
