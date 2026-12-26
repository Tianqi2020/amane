import { Badge, Group, Stack, Text, Tooltip } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { FacetNameBrief, FacetNameSourcesItem } from "@/client/types.gen";
import { OriginLink } from "@/components/common/origin-link";

/** 旧 NFO 在原始快照里的键; 其余键就是站点名. */
const LEGACY_NFO = "local_nfo";
/** 手动写入 (编辑、合并、人工审核) 在 field_sources 里的来源记号, 不是站点名. */
const MANUAL = "manual";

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
      color={site === LEGACY_NFO || site === MANUAL ? "gray" : "blue"}
    >
      {site === LEGACY_NFO
        ? t("facetDedup.sources.legacyNfo")
        : site === MANUAL
          ? t("facetDedup.sources.manual")
          : site}
      {num != null ? ` ${num}` : ""}
    </Badge>
  );
}

/** 一个写法的各站来源计数: 精确来源与推断来源的站点徽标分开显示 (只有计数, 没有影片明细). */
export function SourceCounts({
  sources,
  inferredSources,
}: {
  sources: Record<string, number>;
  inferredSources: Record<string, number>;
}) {
  const { t } = useTranslation("nfoReviews");
  const exact = Object.entries(sources);
  const inferred = Object.entries(inferredSources);
  return (
    <Group gap={4} wrap="wrap">
      {exact.map(([site, num]) => (
        <SourceBadge key={site} site={site} num={num} />
      ))}
      {inferred.length > 0 && (
        <Tooltip label={t("facetDedup.sources.inferredHint")} multiline maw={320}>
          <Text size="xs" c="dimmed">
            {t("facetDedup.sources.inferred")}
          </Text>
        </Tooltip>
      )}
      {inferred.map(([site, num]) => (
        <SourceBadge key={`i-${site}`} site={site} num={num} inferred />
      ))}
    </Group>
  );
}

/** 一个写法的影片明细 (番号点开进影片详情, 各带给出该写法的站点). 计数不重复显示, 由 ``SourceCounts`` 负责. */
export function FacetNameSources({ info }: { info: FacetNameSourcesItem | undefined }) {
  const { t } = useTranslation("nfoReviews");
  if (info == null || info.total === 0) return null;
  return (
    <Stack gap={2}>
      <Group gap="xs">
        {info.films.map((film) => (
          <Group key={film.id} gap={4} wrap="nowrap">
            <OriginLink kind="meta" id={film.id}>
              <Text size="xs" ff="monospace" span>
                {film.number}
              </Text>
            </OriginLink>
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

/** 列表里每个写法直接列出的前几部影片 (番号链到影片详情, 返回时回到本页); 其余点「来源」展开. */
export function BriefFilms({ brief }: { brief: FacetNameBrief | undefined }) {
  const { t } = useTranslation("nfoReviews");
  const films = brief?.films ?? [];
  if (brief == null || films.length === 0) return null;
  return (
    <Group gap="xs" data-testid="facet-brief-films">
      {films.map((film) => (
        <OriginLink key={film.id} kind="meta" id={film.id}>
          <Text size="xs" ff="monospace" span>
            {film.number}
          </Text>
        </OriginLink>
      ))}
      <Text size="xs" c="dimmed">
        {t("facetDedup.sources.total", { num: brief.total })}
      </Text>
    </Group>
  );
}
