import { AspectRatio, Box, Stack, Text, UnstyledButton } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { SeriesWorkItem } from "@/client/types.gen";
import { type CoverMarkContents, CoverMarks } from "@/components/cover-marks/cover-marks";
import { FanartLightbox } from "@/components/media/fanart-lightbox";
import { ProxyImage } from "@/components/media/proxy-image";
import { proxyImageUrl } from "@/lib/utils";

export const SERIES_COVER_RATIO = 3 / 2;

export interface SeriesWorkImages {
  number: string;
  cover_url: string | null;
  /** 片库里已有同号影片时它的封面; 有它就用它, 不用缓存图 (已入库的作品不下图). */
  library_cover_url?: string | null;
  /** (fork) 片库里那部影片的剧照, 有片库封面时代替缓存剧照. */
  library_still_urls?: Array<string>;
  image_status: SeriesWorkItem["image_status"];
  cover_local: string | null;
  still_urls?: Array<string>;
}

/**
 * (fork) 卡片是 3:2 的横框: 宽高比低于这个值的图 (只配信作品的竖版封面、方图) 铺满后只剩中间一段,
 * 改用下一个候选 (剧照, 海报墙再换下一部代表作); 候选全是竖图时整张缩进框里显示.
 */
const LANDSCAPE_MIN_RATIO = 1.2;

export function coverSrc(work: SeriesWorkImages): string | null {
  return (
    proxyImageUrl(work.library_cover_url) ??
    work.cover_local ??
    (work.image_status === "pending" ? work.cover_url : null)
  );
}

function stillSrcs(work: SeriesWorkImages): string[] {
  if (work.library_cover_url) {
    return (work.library_still_urls ?? []).flatMap((url) => proxyImageUrl(url) ?? []);
  }
  return work.still_urls ?? [];
}

/**
 * (fork) 查看器里这部作品的图: 封面 (加载失败或没有时不放) + 剧照; 首张与卡片显示的那张一致 ——
 * 封面判出是竖图时, 卡片换成了第一张横版图, 这里也把它提到最前. ``ratios`` 是已加载过的图的宽高比 (失败记 0).
 */
export function viewableImages(
  work: SeriesWorkImages,
  ratios: ReadonlyMap<string, number>,
): string[] {
  const cover = coverSrc(work);
  const all = [...(cover && ratios.get(cover) !== 0 ? [cover] : []), ...stillSrcs(work)];
  const first = all.find((src) => (ratios.get(src) ?? LANDSCAPE_MIN_RATIO) >= LANDSCAPE_MIN_RATIO);
  return first === undefined ? all : [first, ...all.filter((src) => src !== first)];
}

/** 一部作品的取图候选: 封面在前, 剧照按序接在后面. */
function workCandidates(work: SeriesWorkImages): string[] {
  const cover = coverSrc(work);
  return [...(cover ? [cover] : []), ...stillSrcs(work)];
}

/**
 * 系列作品封面: 优先用刷新清单时缓存到本地的封面 (``cover_local``); 所有候选都是占位图时显示「未找到图片」;
 * 已入库的作品用片库里那部影片的封面与剧照; 还没缓存时才临时外链来源封面 (可能是下架后的占位图, 刷新清单后会换成本地图).
 * 封面一般是横版封套大图 (``crawlers/series.py`` 把 ps 小图换成 pl), 是竖图时卡片改显示第一张横版剧照;
 * 点开与片库详情同一个全屏查看器, 封面原样在前, 剧照接在后面.
 */
export function SeriesWorkCover({
  work,
  alternates = [],
  readOnly = false,
  marks,
  onOpen,
  onImageRatio,
}: {
  work: SeriesWorkImages;
  /** (fork) 海报墙的其它代表作候选: 这部作品的封面与剧照都不是横版时依次换用. */
  alternates?: SeriesWorkImages[];
  /** 只读 (悬浮窗里的版本作品卡、海报墙): 只显示封面, 不能点开看图. */
  readOnly?: boolean;
  /** 封面上除剧照张数以外的标记. */
  marks?: CoverMarkContents<"work">;
  /** (fork) 给了就由调用方开查看器 (「全部作品」要能换作品), 这里不再自带. */
  onOpen?: () => void;
  /** (fork) 某张图加载完的宽高比, 失败记 0 (调用方据此排查看器里的图). */
  onImageRatio?: (src: string, ratio: number) => void;
}) {
  const { t } = useTranslation("seriesGaps");
  // 按地址记加载后的宽高比 (失败记 0), 而不是记一个布尔值: 刷新后地址变了 (例如缓存图替换外链) 会重新判.
  const [ratios, setRatios] = useState<ReadonlyMap<string, number>>(() => new Map());
  const [open, setOpen] = useState(false);
  const record = (src: string, ratio: number) => {
    setRatios((prev) => (prev.get(src) === ratio ? prev : new Map(prev).set(src, ratio)));
    onImageRatio?.(src, ratio);
  };
  const candidates = [...new Set([work, ...alternates].flatMap(workCandidates))];
  // 当前候选: 第一个还没判过或判为横版的; 都判过且没有横版时退回第一张加载成功的竖图.
  const landscape = candidates.find(
    (src) => (ratios.get(src) ?? LANDSCAPE_MIN_RATIO) >= LANDSCAPE_MIN_RATIO,
  );
  const shown = landscape ?? candidates.find((src) => (ratios.get(src) ?? 0) > 0);
  const shownRatio = shown === undefined ? undefined : ratios.get(shown);
  const stills = stillSrcs(work);

  const placeholder = (
    <Box bg="var(--mantine-color-default-hover)" style={{ display: "grid" }}>
      <Stack gap={2} style={{ placeSelf: "center" }} align="center">
        <Text size="sm" ff="monospace" c="dimmed" ta="center">
          {work.number}
        </Text>
        {work.image_status === "not_found" && (
          <Text size="xs" c="dimmed" ta="center">
            {t("imageNotFound")}
          </Text>
        )}
        {work.image_status === "failed" && (
          <Text size="xs" c="dimmed" ta="center">
            {t("imageFailed")}
          </Text>
        )}
      </Stack>
    </Box>
  );

  const image =
    shown === undefined ? (
      placeholder
    ) : (
      <ProxyImage
        key={shown}
        src={shown}
        alt={work.number}
        loading="lazy"
        referrerPolicy="no-referrer"
        data-testid="series-work-image"
        style={{
          objectFit:
            shownRatio !== undefined && shownRatio < LANDSCAPE_MIN_RATIO ? "contain" : "cover",
          // 判出宽高比之前不显示, 免得竖图先露一下再换掉.
          opacity: shownRatio === undefined ? 0 : 1,
        }}
        onLoad={(e) => {
          const { naturalWidth, naturalHeight } = e.currentTarget;
          record(shown, naturalHeight > 0 ? naturalWidth / naturalHeight : 0);
        }}
        onError={() => {
          record(shown, 0);
        }}
      />
    );

  const viewable = viewableImages(work, ratios);
  const opens = !readOnly && viewable.length > 0;
  const overlay = (
    <CoverMarks
      surface="work"
      marks={{
        ...marks,
        stills: opens && stills.length > 0 && { label: t("stillsBadge", { count: stills.length }) },
      }}
    />
  );
  const frame = <AspectRatio ratio={SERIES_COVER_RATIO}>{image}</AspectRatio>;
  if (!opens) {
    return (
      <Box pos="relative">
        {frame}
        {overlay}
      </Box>
    );
  }
  return (
    <>
      <Box pos="relative">
        <UnstyledButton
          onClick={() => (onOpen ? onOpen() : setOpen(true))}
          aria-label={
            stills.length > 0 ? t("showStills", { count: stills.length }) : t("enlargeCover")
          }
          w="100%"
          style={{ display: "block", cursor: "zoom-in" }}
        >
          {frame}
        </UnstyledButton>
        {/* 标记放在按钮外面: 能点的标记不嵌在按钮里, 空处与不能点的标记仍点开大图 */}
        {overlay}
      </Box>
      {open && <FanartLightbox images={viewable} onClose={() => setOpen(false)} />}
    </>
  );
}
