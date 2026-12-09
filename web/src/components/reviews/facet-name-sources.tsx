import { Badge, Group, Stack, Text } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import type { FacetNameSourcesItem } from "@/client/types.gen";

/** 旧 NFO 在原始快照里的键; 其余键就是站点名. */
const LEGACY_NFO = "local_nfo";

export function SourceBadge({
  site,
  num,
  inferred = false,
}: {
  site: string;
  num?: number;
  inferred?: boolean;
}) {
  const { t } = useTranslation("nfoReviews");
  return (
    <Badge
      size="xs"
      variant={inferred ? "outline" : "light"}
      color={site === LEGACY_NFO ? "gray" : "blue"}
      tt="none"
    >
      {site === LEGACY_NFO ? t("facetDedup.sources.legacyNfo") : site}
      {num != null ? ` ${num}` : ""}
    </Badge>
  );
}

/** 一个写法的信息来源: 精确来源与推断来源的站点徽标分开显示, 并列出番号 (点开进影片详情). */
export function FacetNameSources({ info }: { info: FacetNameSourcesItem | undefined }) {
  const { t } = useTranslation("nfoReviews");
  if (info == null || info.total === 0) return null;
  const exact = Object.entries(info.sources);
  const inferred = Object.entries(info.inferred_sources);
  return (
    <Stack gap={2}>
      <Group gap={4} wrap="wrap">
        {exact.map(([site, num]) => (
          <SourceBadge key={site} site={site} num={num} />
        ))}
        {inferred.length > 0 && (
          <Text size="xs" c="dimmed" title={t("facetDedup.sources.inferredHint")}>
            {t("facetDedup.sources.inferred")}
          </Text>
        )}
        {inferred.map(([site, num]) => (
          <SourceBadge key={`i-${site}`} site={site} num={num} inferred />
        ))}
      </Group>
      <Group gap="xs">
        {info.films.map((film) => (
          <Group key={film.id} gap={4} wrap="nowrap">
            <Link to="/meta/$metadataId" params={{ metadataId: String(film.id) }}>
              <Text size="xs" ff="monospace" span>
                {film.number}
              </Text>
            </Link>
            {film.sources.map((site) => (
              <SourceBadge key={site} site={site} inferred={!film.exact} />
            ))}
          </Group>
        ))}
        {info.total > info.films.length && (
          <Text size="xs" c="dimmed">
            {t("facetDedup.sources.more", { num: info.total - info.films.length })}
          </Text>
        )}
      </Group>
    </Stack>
  );
}
