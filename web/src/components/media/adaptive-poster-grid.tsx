import { Box, Group } from "@mantine/core";
import { useElementSize } from "@mantine/hooks";
import { useEffect } from "react";
import { useRatioRefresh } from "@/hooks/use-ratio-refresh";
import { adaptiveShortEdge, adaptiveTileWidth, layoutAdaptiveRows } from "@/lib/media/adaptive";
import {
  DEFAULT_POSTER_RATIO,
  posterEntries,
  type PosterEntriesSource,
} from "@/lib/media/poster-image";
import { PosterCard } from "./poster-card";

/** 与列宽相等的栅格 (`SimpleGrid` 的 md 间距) 对齐. */
const GAP_PX = 16;

/**
 * 上一次测到的容器宽度, 连同当时的视口宽度.
 *
 * 行切分依赖容器宽度, 而宽度要到下一帧才能测到. 路由回退的滚动恢复发生在首帧提交内, 首帧没有行就没有
 * 高度, 恢复位置被限制为列表顶部. 重挂载时先按上一次的宽度排版, 首帧即具备正确的高度与恢复位置.
 * 视口宽度变化后不复用旧值: 旧宽度对当前视口不成立, 首帧留空, 等测量结果重排.
 */
let lastContainerSize: { viewport: number; container: number } | null = null;

function cachedContainerWidth(): number {
  return lastContainerSize?.viewport === window.innerWidth ? lastContainerSize.container : 0;
}

/**
 * (fork) 接近标准竖版比例的海报一律按标准比例显示 (裁掉几个像素), 同一行竖版卡片等高;
 * 明显不同的比例 (横版、方图、细长图) 照原比例.
 */
const PORTRAIT_SNAP = 0.08;

function displayRatio(ratio: number): number {
  return Math.abs(ratio - DEFAULT_POSTER_RATIO) <= PORTRAIT_SNAP ? DEFAULT_POSTER_RATIO : ratio;
}

/** 两种栅格共用的入参. */
export interface PosterGridBodyProps extends PosterEntriesSource {
  /** 传入时海报显示演员出演时年龄. */
  actorBirthday?: string | null;
  /** 传入时进入选择模式 (片库批量操作). */
  selection?: PosterSelection;
}

export interface PosterSelection {
  selected: { has: (id: number) => boolean };
  onToggle: (id: number) => void;
}

/**
 * 短边锚定的自适应栅格: 每张图的短边一样长, 横版更宽、竖版更高, 行内高度参差而文字随图.
 *
 * 行以「行首条目 id」作 key, 追加一页时既有行不重挂载; 卡片自身 memo, 入参未变的卡片跳过重渲染.
 * 图片比例要等加载完才知道, 首屏先按竖版比例排, 图片陆续到达后重排 (按帧合并, 见 `useRatioRefresh`).
 * 容器宽度未知时沿用上一次的测量结果 (见 `lastContainerSize`).
 */
export function AdaptivePosterGrid({ actorBirthday, selection, ...source }: PosterGridBodyProps) {
  const { ref, width } = useElementSize<HTMLDivElement>();
  const requestLayout = useRatioRefresh();

  useEffect(() => {
    if (width > 0) lastContainerSize = { viewport: window.innerWidth, container: width };
  }, [width]);

  const containerWidth = width > 0 ? width : cachedContainerWidth();
  const entries = posterEntries(source).map((entry) => ({
    ...entry,
    ratio: displayRatio(entry.ratio),
  })); // (fork)
  const shortEdge = adaptiveShortEdge(containerWidth);
  const rows = layoutAdaptiveRows(
    entries.map((entry) => entry.ratio),
    containerWidth,
    GAP_PX,
    shortEdge,
  );

  return (
    <Box ref={ref}>
      {rows.map((row) => {
        const rowEntries = entries.slice(row.start, row.start + row.count);
        return (
          <Group
            key={rowEntries[0].item.id}
            gap={GAP_PX}
            wrap="nowrap"
            align="flex-start"
            mb={GAP_PX}
          >
            {rowEntries.map(({ item, url, ratio }) => (
              <Box
                key={item.id}
                style={{ width: adaptiveTileWidth(ratio, shortEdge, row.scale), flexShrink: 0 }}
              >
                <PosterCard
                  item={item}
                  actorBirthday={actorBirthday}
                  imageUrl={url}
                  imageRatio={ratio}
                  onImageRatioChange={requestLayout}
                  selectable={selection != null}
                  selected={selection?.selected.has(item.id)}
                  onToggleSelect={selection?.onToggle}
                />
              </Box>
            ))}
          </Group>
        );
      })}
    </Box>
  );
}
