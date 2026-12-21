// (fork) 系列行的左右翻: 一行放不下时两侧各有一个和影片卡片一样高的箭头区, 紧挨影片外侧, 不压住影片.
// 鼠标移到箭头区立即翻并持续翻, 点一下翻一部; 停在最左 / 最右那部影片上要等设置里的秒数才自动翻 (设置默认关).
// 翻页循环. 两端的悬停挂在位置格上而不是影片上: 翻页后格子不动, 鼠标没动就不会触发离开.
import { Box, SimpleGrid, UnstyledButton } from "@mantine/core";
import { IconChevronLeft, IconChevronRight } from "@tabler/icons-react";
import { type PointerEvent, useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { MetadataListItem } from "@/client/types.gen";
import { OverlayChip, OverlayChipLabel } from "@/components/media/overlay-chip";
import type { PosterSelection } from "@/components/media/adaptive-poster-grid";
import { PosterCard } from "@/components/media/poster-card";
import { DEFAULT_POSTER_RATIO } from "@/lib/media/poster-image";
import { SHELF_FLIP_INTERVAL_MS, shelfWindow, stepShelfOffset } from "@/lib/series-shelf";
import classes from "./shelf-carousel.module.css";

type Direction = -1 | 1;

export interface ShelfEdgeHover {
  enabled: boolean;
  seconds: number;
}

function useShelfFlip(total: number, scrollable: boolean, edge: ShelfEdgeHover) {
  const [offset, setOffset] = useState(0);
  const [pending, setPending] = useState<Direction | null>(null);
  const interval = useRef<ReturnType<typeof setInterval> | undefined>(undefined);
  const wait = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const stop = useCallback(() => {
    clearInterval(interval.current);
    clearTimeout(wait.current);
    interval.current = undefined;
    wait.current = undefined;
    setPending(null);
  }, []);

  const step = useCallback(
    (direction: Direction) => setOffset((current) => stepShelfOffset(current, total, direction)),
    [total],
  );

  const run = useCallback(
    (direction: Direction) => {
      clearInterval(interval.current);
      interval.current = setInterval(() => step(direction), SHELF_FLIP_INTERVAL_MS);
    },
    [step],
  );

  const enterZone = useCallback(
    (direction: Direction) => {
      if (!scrollable) return;
      stop();
      step(direction);
      run(direction);
    },
    [scrollable, stop, step, run],
  );

  const enterEdge = useCallback(
    (direction: Direction) => {
      if (!scrollable || !edge.enabled) return;
      stop();
      setPending(direction);
      wait.current = setTimeout(() => {
        wait.current = undefined;
        setPending(null);
        step(direction);
        run(direction);
      }, edge.seconds * 1000);
    },
    [scrollable, edge.enabled, edge.seconds, stop, step, run],
  );

  // 卸载时停掉计时器. 放得下以后 (窗口变宽) 残留的计时器只会挪动起点, 整行照样全显示, 下次离开时清掉.
  useEffect(
    () => () => {
      clearInterval(interval.current);
      clearTimeout(wait.current);
    },
    [],
  );

  return { offset, pending, step, stop, enterZone, enterEdge };
}

/** 触屏点按也会先发 pointerenter, 只认鼠标, 免得点一下翻两部. */
function fromMouse(handler: () => void) {
  return (event: PointerEvent) => {
    if (event.pointerType === "mouse") handler();
  };
}

export function ShelfCarousel({
  items,
  perRow,
  edge,
  selection,
}: {
  /** 这个系列的影片, 最新的在前. */
  items: readonly MetadataListItem[];
  perRow: number;
  edge: ShelfEdgeHover;
  /** 选择模式; 此时边上那部不自动翻, 免得勾选时影片被换掉. */
  selection?: PosterSelection;
}) {
  const { t } = useTranslation("metadata");
  const scrollable = items.length > perRow;
  const flip = useShelfFlip(
    items.length,
    scrollable,
    selection === undefined ? edge : { ...edge, enabled: false },
  );
  const visible = shelfWindow(items, flip.offset, perRow);

  const arrow = (direction: Direction) => (
    <UnstyledButton
      className={classes.arrow}
      // 放得下时只隐藏不拿掉: 各行的影片左右对齐.
      style={{ visibility: scrollable ? "visible" : "hidden" }}
      aria-hidden={!scrollable}
      tabIndex={scrollable ? 0 : -1}
      aria-label={direction < 0 ? t("libraryShelf.prev") : t("libraryShelf.next")}
      onPointerEnter={fromMouse(() => flip.enterZone(direction))}
      onPointerLeave={flip.stop}
      onClick={() => flip.step(direction)}
    >
      {direction < 0 ? <IconChevronLeft size={20} /> : <IconChevronRight size={20} />}
    </UnstyledButton>
  );

  return (
    <div className={classes.row}>
      {arrow(-1)}
      <SimpleGrid cols={perRow} spacing="md" className={classes.films}>
        {visible.map((item, slot) => {
          const edgeDirection: Direction | null =
            slot === 0 ? -1 : slot === visible.length - 1 ? 1 : null;
          return (
            <Box
              // 位置格的 key 是格号: 翻页只换格子里的影片.
              key={slot}
              pos="relative"
              data-slot={slot}
              onPointerEnter={
                edgeDirection != null ? fromMouse(() => flip.enterEdge(edgeDirection)) : undefined
              }
              onPointerLeave={edgeDirection != null ? flip.stop : undefined}
            >
              <PosterCard
                item={item}
                imageRatio={DEFAULT_POSTER_RATIO}
                selectable={selection !== undefined}
                selected={selection?.selected.has(item.id)}
                onToggleSelect={selection?.onToggle}
              />
              {flip.pending != null && flip.pending === edgeDirection && (
                <div className={classes.pending} aria-live="polite">
                  <OverlayChip>
                    <OverlayChipLabel>
                      {t(flip.pending < 0 ? "libraryShelf.flipPrevIn" : "libraryShelf.flipNextIn", {
                        count: edge.seconds,
                      })}
                    </OverlayChipLabel>
                  </OverlayChip>
                  <span className={classes.bar} style={{ animationDuration: `${edge.seconds}s` }} />
                </div>
              )}
            </Box>
          );
        })}
      </SimpleGrid>
      {arrow(1)}
    </div>
  );
}
