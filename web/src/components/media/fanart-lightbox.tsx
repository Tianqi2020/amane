import { Box, Group, Loader, Portal, Text } from "@mantine/core";
import { useDisclosure, useHotkeys } from "@mantine/hooks";
import { IconChevronLeft, IconChevronRight, IconX } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
} from "react";
import { proxyImageUrl } from "@/lib/utils";
import { useQueuedImageUrl } from "@/lib/image-loader";
import { ProxyImage } from "@/components/media/proxy-image";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";

/** 触屏切换的判定: 水平位移超过它, 且明显偏水平 (纵向留给页面滚动). */
const SWIPE_MIN_DISTANCE_PX = 48;
/** 滑动结束后这段时间内的 click 视为该次滑动带来的, 不当作点击遮罩关闭. */
const SWIPE_CLICK_SUPPRESS_MS = 500;

/** 看图时点图的行为: zoom = 切换原尺寸 (默认); close = 点图关闭, 图外两侧黑底点击翻页. */
export type LightboxImageClick = "zoom" | "close";

/** close 模式下图外两侧翻页区的最小宽度 (窄窗口里图再宽也要留出可点的位置). */
const SIDE_ZONE_MIN_PX = 64;

interface FanartLightboxProps {
  images: string[];
  initialIndex?: number;
  onClose: () => void;
  imageClick?: LightboxImageClick;
}

/** 按钮按下时不让它拿走焦点 (否则点完再按方向键会出焦点框); 键盘 Tab 到按钮仍有焦点框. */
const keepFocus = (e: MouseEvent) => e.preventDefault();

/** Fullscreen image viewer with keyboard prev/next/escape and intrinsic resolution. */
export function FanartLightbox({
  images,
  initialIndex = 0,
  onClose,
  imageClick = "zoom",
}: FanartLightboxProps) {
  const closeOnImageClick = imageClick === "close";
  // Portal 的内容晚一拍才挂上, 所以用回调 ref 在节点出现时取焦点.
  const rootRef = useCallback((node: HTMLDivElement | null) => {
    node?.focus({ preventScroll: true });
  }, []);
  const { t } = useTranslation("common");
  const [index, setIndex] = useState(() =>
    Math.min(Math.max(initialIndex, 0), Math.max(images.length - 1, 0)),
  );
  const [loading, setLoading] = useState(true);
  const [resolution, setResolution] = useState<{ w: number; h: number } | null>(null);
  // 原尺寸查看: 纵向长图 / 大图缩进视口后看不清, 点图切到原尺寸并可滚动, 再点回到适应窗口.
  const [zoomed, setZoomed] = useState(false);
  const imgRef = useRef<HTMLImageElement>(null);

  // 触屏滑动切换: 起手点与"这次滑动已经切换过"的时刻. 横向拖动不算页面的滚动手势, 浏览器随后仍可能补一次
  // click, 那次不能把预览关掉.
  const swipeStartRef = useRef<{ id: number; x: number; y: number } | null>(null);
  const swipeHandledAtRef = useRef(0);

  const goTo = useCallback(
    (step: number) => {
      setIndex((i) => {
        const next = i + step;
        if (next < 0) return images.length - 1;
        if (next > images.length - 1) return 0;
        return next;
      });
    },
    [images.length],
  );

  // 刚结束的滑动不算点击: 横向拖动之后浏览器可能仍补一次 click.
  const justSwiped = () => Date.now() - swipeHandledAtRef.current < SWIPE_CLICK_SUPPRESS_MS;

  const handlePointerDown = (event: PointerEvent<HTMLDivElement>) => {
    // 鼠标的按钮与方向键原样保留, 只接管触摸.
    swipeStartRef.current =
      event.pointerType === "touch"
        ? { id: event.pointerId, x: event.clientX, y: event.clientY }
        : null;
  };

  const handlePointerUp = (event: PointerEvent<HTMLDivElement>) => {
    const start = swipeStartRef.current;
    swipeStartRef.current = null;
    // 原尺寸下横向拖动是在看图, 不切换.
    if (zoomed) return;
    if (start == null || start.id !== event.pointerId) return;
    const dx = event.clientX - start.x;
    const dy = event.clientY - start.y;
    if (Math.abs(dx) < SWIPE_MIN_DISTANCE_PX || Math.abs(dx) <= Math.abs(dy)) return;
    swipeHandledAtRef.current = Date.now();
    goTo(dx < 0 ? 1 : -1);
  };

  const src = images.length > 0 ? (proxyImageUrl(images[index]) ?? images[index]) : "";
  const { src: queuedSrc, release } = useQueuedImageUrl(src);

  const [seenSrc, setSeenSrc] = useState(queuedSrc);
  if (queuedSrc !== seenSrc) {
    setSeenSrc(queuedSrc);
    setLoading(true);
    setResolution(null);
    setZoomed(false);
  }

  // 缓存命中在 layout 阶段同步完成 (勿在 ref 回调里 setState).
  useLayoutEffect(() => {
    if (!queuedSrc) return;
    const el = imgRef.current;
    if (el?.complete && el.naturalWidth > 0) {
      setResolution({ w: el.naturalWidth, h: el.naturalHeight });
      setLoading(false);
    }
  }, [queuedSrc]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onClose]);

  // 打开时清掉页面上已有的选区, 并把焦点放到看图层上; 关闭后焦点还给点开它的元素.
  const [opener] = useState(() => document.activeElement);
  useEffect(() => {
    window.getSelection()?.removeAllRanges();
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected) {
        opener.focus({ preventScroll: true });
      }
    };
  }, [opener]);

  useHotkeys(
    closeOnImageClick
      ? [
          ["ArrowLeft", () => goTo(-1)],
          ["ArrowUp", () => goTo(-1)],
          ["ArrowRight", () => goTo(1)],
          ["ArrowDown", () => goTo(1)],
        ]
      : [
          ["ArrowLeft", () => goTo(-1)],
          ["ArrowRight", () => goTo(1)],
        ],
  );

  if (images.length === 0 || !src) return null;

  const multi = images.length > 1;
  // 与下方适应窗口的上限 (90% 视口) 同一口径: 原图比它大才有放大的意义.
  const canZoom =
    !closeOnImageClick &&
    resolution != null &&
    (resolution.w > window.innerWidth * 0.9 || resolution.h > window.innerHeight * 0.9);

  // Portal 出 Modal: 打开态带 transform, 会把 position:fixed 的包含块收成弹窗,
  // 大图被 overflow 裁切. 高于 Overlay(400) / Affix, 低于 max.
  // 拦截 mousedown 以免点预览被 Modal 当成 click-outside.
  return (
    <Portal>
      <Box
        ref={rootRef}
        tabIndex={-1}
        pos="fixed"
        inset={0}
        style={{
          zIndex: 500,
          background: "rgba(0,0,0,0.92)",
          touchAction: zoomed ? "auto" : "pan-y",
          // 连点图片时浏览器会把它选中 (整图盖蓝, 窗口失焦时发灰), 看图层里不允许选中.
          userSelect: "none",
          WebkitUserSelect: "none",
          outline: "none",
        }}
        onMouseDown={(e) => e.stopPropagation()}
        onPointerDown={handlePointerDown}
        onPointerUp={handlePointerUp}
        onPointerCancel={() => {
          swipeStartRef.current = null;
        }}
        onClick={(e) => {
          e.stopPropagation();
          if (justSwiped()) return;
          onClose();
        }}
      >
        <HintedActionIcon
          label={t("actions.close")}
          variant="subtle"
          color="gray"
          size="lg"
          pos="absolute"
          top={16}
          right={16}
          style={{ zIndex: 1 }}
          onMouseDown={keepFocus}
          onClick={onClose}
        >
          <IconX size={20} />
        </HintedActionIcon>

        <Group
          gap="sm"
          pos="absolute"
          top={20}
          left="50%"
          style={{ transform: "translateX(-50%)", zIndex: 1 }}
          wrap="nowrap"
        >
          <Text size="sm" c="dimmed">
            {index + 1} / {images.length}
          </Text>
          {resolution && (
            <Text size="sm" c="gray.5">
              {resolution.w} × {resolution.h}
            </Text>
          )}
        </Group>

        {multi && (
          <HintedActionIcon
            label={t("actions.previous")}
            variant="subtle"
            color="gray"
            size="xl"
            pos="absolute"
            left={16}
            top="50%"
            style={{ transform: "translateY(-50%)", zIndex: 1 }}
            onMouseDown={keepFocus}
            onClick={(e) => {
              e.stopPropagation();
              goTo(-1);
            }}
          >
            <IconChevronLeft size={28} />
          </HintedActionIcon>
        )}

        {multi && (
          <HintedActionIcon
            label={t("actions.next")}
            variant="subtle"
            color="gray"
            size="xl"
            pos="absolute"
            right={16}
            top="50%"
            style={{ transform: "translateY(-50%)", zIndex: 1 }}
            onMouseDown={keepFocus}
            onClick={(e) => {
              e.stopPropagation();
              goTo(1);
            }}
          >
            <IconChevronRight size={28} />
          </HintedActionIcon>
        )}

        <Box
          h="100%"
          py="xl"
          px={closeOnImageClick ? 0 : "xl"}
          style={
            zoomed
              ? { display: "flex", overflow: "auto" }
              : closeOnImageClick
                ? { display: "flex", alignItems: "stretch", justifyContent: "center" }
                : {
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    pointerEvents: "none",
                  }
          }
        >
          {closeOnImageClick && (
            // 图外两侧的黑底: 多张时点击翻页 (不盖住图片本身); 只有一张时点击落到根节点关闭.
            <div
              data-testid="lightbox-prev-zone"
              style={{
                flex: "1 1 0",
                minWidth: SIDE_ZONE_MIN_PX,
                cursor: multi ? "pointer" : undefined,
              }}
              onClick={
                multi
                  ? (e) => {
                      e.stopPropagation();
                      if (justSwiped()) return;
                      goTo(-1);
                    }
                  : undefined
              }
            />
          )}
          {loading && (
            <Loader
              color="gray"
              style={{
                position: "absolute",
                top: "50%",
                left: "50%",
                transform: "translate(-50%, -50%)",
                zIndex: 1,
                pointerEvents: "none",
              }}
            />
          )}
          <div
            style={
              closeOnImageClick
                ? { display: "flex", alignItems: "center", minWidth: 0, flex: "0 1 auto" }
                : { display: "contents" }
            }
          >
            <img
              ref={imgRef}
              key={queuedSrc}
              src={queuedSrc ?? undefined}
              alt={`fanart-${index}`}
              referrerPolicy="no-referrer"
              draggable={false}
              style={{
                // 原尺寸时用 margin:auto 居中: flex 居中在内容超出时会裁掉起始一侧, 滚不到.
                ...(zoomed
                  ? { margin: "auto", flexShrink: 0 }
                  : {
                      maxHeight: "calc(var(--amane-vh) * 0.9)",
                      maxWidth: closeOnImageClick
                        ? `calc(100vw - ${2 * SIDE_ZONE_MIN_PX}px)`
                        : "90vw",
                      objectFit: "contain",
                    }),
                pointerEvents: "auto",
                cursor: closeOnImageClick
                  ? "zoom-out"
                  : canZoom
                    ? zoomed
                      ? "zoom-out"
                      : "zoom-in"
                    : undefined,
                opacity: loading ? 0 : 1,
                transition: "opacity 150ms ease",
                userSelect: "none",
                WebkitUserSelect: "none",
              }}
              onDragStart={(e) => e.preventDefault()}
              onMouseDown={(e) => e.preventDefault()}
              onClick={(e) => {
                e.stopPropagation();
                if (justSwiped()) return;
                if (closeOnImageClick) onClose();
                else if (canZoom) setZoomed((z) => !z);
              }}
              onLoad={(e) => {
                release();
                const img = e.currentTarget;
                setResolution(
                  img.naturalWidth > 0 && img.naturalHeight > 0
                    ? { w: img.naturalWidth, h: img.naturalHeight }
                    : null,
                );
                setLoading(false);
              }}
              onError={() => {
                release();
                setResolution(null);
                setLoading(false);
              }}
            />
          </div>
          {closeOnImageClick && (
            <div
              data-testid="lightbox-next-zone"
              style={{
                flex: "1 1 0",
                minWidth: SIDE_ZONE_MIN_PX,
                cursor: multi ? "pointer" : undefined,
              }}
              onClick={
                multi
                  ? (e) => {
                      e.stopPropagation();
                      if (justSwiped()) return;
                      goTo(1);
                    }
                  : undefined
              }
            />
          )}
        </Box>
      </Box>
    </Portal>
  );
}

interface ThumbStripProps {
  images: string[];
  /** Visible thumb limit; remainder shown as +N (still opens lightbox). Default: all. */
  maxVisible?: number;
  thumbStyle?: CSSProperties;
  /** Called after opening lightbox; use to stopPropagation from parent selectors. */
  onThumbClick?: (e: MouseEvent) => void;
  empty?: ReactNode;
}

/** Thumbnail strip that opens FanartLightbox on click. */
export function FanartStrip({
  images,
  maxVisible,
  thumbStyle,
  onThumbClick,
  empty = null,
}: ThumbStripProps) {
  const { t } = useTranslation("common");
  const [opened, { open, close }] = useDisclosure(false);
  const [start, setStart] = useState(0);
  // 加载失败的图 (上游下架只剩占位图等): 显示「未找到图片」而不是破图 (Q201).
  const [failed, setFailed] = useState<ReadonlySet<string>>(() => new Set());

  if (images.length === 0) return empty;

  const limit = maxVisible ?? images.length;
  const shown = images.slice(0, limit);
  const rest = images.length - shown.length;
  const size: CSSProperties = {
    width: 96,
    height: 64,
    objectFit: "cover",
    borderRadius: "var(--mantine-radius-sm)",
    display: "block",
    ...thumbStyle,
  };

  function openAt(i: number, e: MouseEvent) {
    e.stopPropagation();
    onThumbClick?.(e);
    setStart(i);
    open();
  }

  return (
    <>
      <Group gap={4} wrap="wrap">
        {shown.map((url, i) => (
          <Box
            key={`${url}-${i}`}
            component="button"
            type="button"
            // (fork) 图未加载时 alt 为空, 按钮名称用「剧照 N」.
            aria-label={t("fanartThumb", { index: i + 1 })}
            onClick={(e) => openAt(i, e)}
            style={{
              padding: 0,
              border: "2px solid transparent",
              borderRadius: "var(--mantine-radius-sm)",
              cursor: "zoom-in",
              // (fork) 图未加载时显示底色占位, 不露出 alt 文字.
              background: "var(--mantine-color-default-hover)",
              lineHeight: 0,
            }}
            onMouseEnter={(e) => {
              e.currentTarget.style.borderColor = "var(--mantine-color-brand-5)";
            }}
            onMouseLeave={(e) => {
              e.currentTarget.style.borderColor = "transparent";
            }}
          >
            {failed.has(url) ? (
              <Text
                component="span"
                size="xs"
                c="dimmed"
                style={{
                  ...size,
                  display: "grid",
                  placeItems: "center",
                  background: "var(--mantine-color-default-hover)",
                }}
              >
                {t("imageNotFound")}
              </Text>
            ) : (
              <ProxyImage
                src={proxyImageUrl(url) ?? url}
                // (fork) alt 留空 (名称在按钮 aria-label), 加载中不露出 alt 文字.
                alt=""
                referrerPolicy="no-referrer"
                style={size}
                placeholder={<span style={size} aria-hidden />}
                onError={() => setFailed((prev) => new Set(prev).add(url))}
              />
            )}
          </Box>
        ))}
        {rest > 0 && (
          <Box
            component="button"
            type="button"
            onClick={(e) => openAt(shown.length, e)}
            style={{
              padding: "0 8px",
              height: size.height ?? 64,
              border: "1px dashed var(--mantine-color-default-border)",
              borderRadius: "var(--mantine-radius-sm)",
              cursor: "zoom-in",
              background: "var(--mantine-color-default-hover)",
              color: "var(--mantine-color-dimmed)",
              fontSize: "var(--mantine-font-size-xs)",
            }}
          >
            +{rest}
          </Box>
        )}
      </Group>
      {opened && <FanartLightbox images={images} initialIndex={start} onClose={close} />}
    </>
  );
}
