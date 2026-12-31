import {
  AspectRatio,
  Box,
  Card,
  Center,
  Checkbox,
  Group,
  Stack,
  Text,
  Tooltip,
} from "@mantine/core";
import { DeleteDiscardedDataButton } from "@/components/metadata/discarded-data-delete"; // (fork)
import { IconUser } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { memo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { MetadataListItem } from "@/client/types.gen";
import { CoverMarks } from "@/components/cover-marks/cover-marks"; // (fork)
import { useMovieMarks } from "@/components/cover-marks/movie-marks"; // (fork)
import { ProxyImage } from "@/components/media/proxy-image";
import { DEFAULT_POSTER_RATIO, posterImageUrl, rememberImageRatio } from "@/lib/media/poster-image";
import { useShownNames, useShownTitle } from "@/lib/localized-names"; // (fork)
import { useInheritedFrom } from "@/lib/origin";

interface PosterCardProps {
  item: MetadataListItem;
  /** 传入时按影片发行日标注演员当时年龄 (演员详情出演墙). */
  actorBirthday?: string | null;
  /** 覆盖卡片图片 (语义检索命中剧照); 未给则使用条目的海报. */
  imageUrl?: string | null;
  /** 图片宽高比; 剧照按 16:9 显示, 默认为海报竖版宽高比. */
  imageRatio?: number;
  /** 实测到图片比例后通知外层重算行宽. */
  onImageRatioChange?: () => void;
  /** 选择模式: 点卡片切换选中而不进入详情, 左上角显示复选框. */
  selectable?: boolean;
  selected?: boolean;
  onToggleSelect?: (id: number) => void;
}

/**
 * 加载失败退化为番号占位块.
 *
 * 走 memo: 列表追加一页或比例到达时, 入参 (条目对象、地址、比例) 未变的卡片跳过重渲染.
 */
export const PosterCard = memo(function PosterCard({
  item,
  actorBirthday,
  imageUrl,
  imageRatio = DEFAULT_POSTER_RATIO,
  onImageRatioChange,
  selectable = false,
  selected = false,
  onToggleSelect,
}: PosterCardProps) {
  const { t } = useTranslation("metadata");
  // (fork) 详情页内嵌的卡片: 把详情页收到的来处原样带下去.
  const inheritedFrom = useInheritedFrom();
  const [errored, setErrored] = useState(false);
  const posterUrl = posterImageUrl(item, imageUrl);
  const showImage = posterUrl && !errored;
  const actors = item.actors ?? [];
  // (fork) 名称中文版: 片名与演员名按显示设置.
  const shownNames = useShownNames();
  const title = useShownTitle(item.title).text;
  const actorsLabel =
    actors.length > 0 ? actors.map((name) => shownNames("actor", name).text).join(" / ") : null;
  const marks = useMovieMarks(item, actorBirthday); // (fork)

  const media = showImage ? (
    <ProxyImage
      src={posterUrl}
      alt={item.number}
      loading="lazy"
      referrerPolicy="no-referrer"
      style={{ display: "block" }}
      onLoad={(event) => {
        const { naturalWidth, naturalHeight } = event.currentTarget;
        if (rememberImageRatio(posterUrl, naturalWidth, naturalHeight)) onImageRatioChange?.();
      }}
      onError={() => setErrored(true)}
    />
  ) : (
    <Center bg="var(--mantine-color-default-hover)" h="100%">
      <Text size="sm" ff="monospace" c="dimmed" ta="center" px="xs">
        {item.number}
      </Text>
    </Center>
  );

  return (
    <Link
      to="/meta/$metadataId"
      params={{ metadataId: String(item.id) }}
      search={inheritedFrom}
      style={{ textDecoration: "none", color: "inherit", display: "block" }}
      onClick={
        selectable
          ? (event) => {
              event.preventDefault();
              onToggleSelect?.(item.id);
            }
          : undefined
      }
    >
      <Card
        padding={0}
        radius="md"
        withBorder
        style={{
          overflow: "hidden",
          ...(selected ? { outline: "2px solid var(--mantine-color-blue-filled)" } : {}),
        }}
      >
        <Box pos="relative">
          {selectable && (
            <Checkbox
              checked={selected}
              onChange={() => onToggleSelect?.(item.id)}
              onClick={(event) => event.stopPropagation()}
              aria-label={t("batchDiscard.selectCard", { number: item.number })}
              style={{ position: "absolute", top: 8, left: 8, zIndex: 2 }}
            />
          )}
          <AspectRatio ratio={imageRatio}>{media}</AspectRatio>
          {/* (fork) 封面上的标记, 按「设置 › 封面标记」显示; 选择模式时整墙一起让开勾选框 */}
          <CoverMarks surface="movie" marks={marks} topInset={selectable ? 26 : 0} />
        </Box>
        <Stack gap={4} p="xs" pos="relative">
          {/* (fork) 弃置片卡片上直接删它的项目数据; 不跟着卡片链接跳转. 放在封面下面: 封面上是标记的固定位置 */}
          {item.discarded_at && !selectable && (
            <Box
              style={{ position: "absolute", top: 6, right: 8 }}
              onClick={(event) => {
                event.preventDefault();
                event.stopPropagation();
              }}
            >
              <DeleteDiscardedDataButton compact metadataId={item.id} number={item.number} />
            </Box>
          )}
          <Text
            size="sm"
            fw={600}
            ff="monospace"
            lineClamp={1}
            pr={item.discarded_at && !selectable ? 28 : 0}
          >
            {item.number}
          </Text>
          {/* (fork) 标题固定占两行、演员行没有也占位: 同一行卡片等高. */}
          <Tooltip label={title} disabled={!title}>
            <Text size="xs" c="dimmed" lineClamp={2} style={{ minHeight: "2lh" }}>
              {title}
            </Text>
          </Tooltip>
          {actorsLabel ? (
            <Group gap={5} wrap="nowrap" align="center" title={actorsLabel}>
              <Box
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexShrink: 0,
                  width: 18,
                  height: 18,
                  borderRadius: "var(--mantine-radius-sm)",
                  background: "var(--mantine-color-grape-filled)",
                  color: "var(--mantine-color-white)",
                }}
              >
                <IconUser size={11} stroke={2.2} />
              </Box>
              <Text
                size="xs"
                fw={600}
                lineClamp={1}
                style={{
                  minWidth: 0,
                  flex: 1,
                  color: "light-dark(var(--mantine-color-grape-7), var(--mantine-color-grape-3))",
                }}
              >
                {actorsLabel}
              </Text>
            </Group>
          ) : (
            <Box h={18} aria-hidden />
          )}
        </Stack>
      </Card>
    </Link>
  );
});
