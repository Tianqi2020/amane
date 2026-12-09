import { Badge, Collapse, Group, Text, UnstyledButton } from "@mantine/core";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { FacetNameSourcesItem } from "@/client/types.gen";

/** 旧 NFO 在原始快照里的键; 其余键就是站点名. */
const LEGACY_NFO = "local_nfo";

export function SourceBadge({ site, num }: { site: string; num?: number }) {
  const { t } = useTranslation("nfoReviews");
  return (
    <Badge size="xs" variant="light" color={site === LEGACY_NFO ? "gray" : "blue"} tt="none">
      {site === LEGACY_NFO ? t("facetDedup.sources.legacyNfo") : site}
      {num != null ? ` ${num}` : ""}
    </Badge>
  );
}

/** 一个写法的信息来源: 各站点的影片数徽标, 可展开看番号 (点开进影片详情). */
export function FacetNameSources({ info }: { info: FacetNameSourcesItem | undefined }) {
  const { t } = useTranslation("nfoReviews");
  const [open, setOpen] = useState(false);
  if (info == null || info.total === 0) return null;
  const entries = Object.entries(info.sources);
  return (
    <div>
      <Group gap={4} wrap="wrap">
        {entries.map(([site, num]) => (
          <SourceBadge key={site} site={site} num={num} />
        ))}
        <UnstyledButton onClick={() => setOpen((v) => !v)} aria-expanded={open}>
          <Text size="xs" c="blue">
            {open ? t("facetDedup.sources.hideFilms") : t("facetDedup.sources.showFilms")}
          </Text>
        </UnstyledButton>
      </Group>
      <Collapse expanded={open}>
        <Group gap="xs" mt={4}>
          {info.films.map((film) => (
            <Group key={film.id} gap={4} wrap="nowrap">
              <Link to="/meta/$metadataId" params={{ metadataId: String(film.id) }}>
                <Text size="xs" ff="monospace" span>
                  {film.number}
                </Text>
              </Link>
              {film.sources.map((site) => (
                <SourceBadge key={site} site={site} />
              ))}
              {!film.exact && (
                <Text size="xs" c="dimmed" span title={t("facetDedup.sources.inexactHint")}>
                  {t("facetDedup.sources.inexact")}
                </Text>
              )}
            </Group>
          ))}
          {info.total > info.films.length && (
            <Text size="xs" c="dimmed">
              {t("facetDedup.sources.more", { num: info.total - info.films.length })}
            </Text>
          )}
        </Group>
        <Text size="xs" c="dimmed" mt={2}>
          {t("facetDedup.sources.note")}
        </Text>
      </Collapse>
    </div>
  );
}
