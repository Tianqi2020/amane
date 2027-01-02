import { Box, Group, Loader, Portal, Text, useMatches } from "@mantine/core";
import { useDisclosure, useHotkeys } from "@mantine/hooks";
import {
  IconChevronLeft,
  IconChevronRight,
  IconChevronsLeft,
  IconChevronsRight,
  IconZoomIn,
  IconZoomOut,
  IconX,
} from "@tabler/icons-react";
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

/** (fork) 能整组切换的一部作品; ``images`` 至少一张, 第一张是封面. */
export interface LightboxWork {
  /** 作品番号, 也是显示在顶上的名字. */
  number: string;
  images: string[];
}

interface FanartLightboxProps {
  images?: string[];
  initialIndex?: number;
  onClose: () => void;
  /**
   * (fork) 作品组: 给了就按作品看图 (忽略 ``images``), 左右各两个按钮 —— 靠图的一对翻当前作品的图,
   * 靠屏幕边的一对换作品 (首尾循环).
   */
  works?: { items: LightboxWork[]; initialNumber: string };
}

const NO_IMAGES: string[] = [];

/** 作品组的按钮位置: 宽屏在两侧中间, 靠图与靠边之间隔开; 窄屏放到底部, 不挡图. */
const GROUP_BUTTON = {
  wide: { outer: 12, inner: 88 },
  narrow: { outer: 8, inner: 68 },
} as const;

/** 按钮按下时不让它拿走焦点 (否则点完再按方向键会出焦点框); 键盘 Tab 到按钮仍有焦点框. */
const keepFocus = (e: MouseEvent) => e.preventDefault();

/** (fork) 看图期间加在 <html> 上: 整页不能选中, 也不显示选区颜色 (见 global.css). */
export const NO_SELECTION_CLASS = "amane-no-selection";

/**
 * 全屏看图: 点图 (原尺寸下除外) 与点图外 (翻页与关闭按钮除外) 都关闭; 方向键 / 按钮 / 横向滑动翻页, 首尾循环.
 * 原尺寸查看由顶栏按钮切换.
 */
export function FanartLightbox({
  images: plainImages = NO_IMAGES,
  initialIndex = 0,
  onClose,
  works,
}: FanartLightboxProps) {
  const [workNumber, setWorkNumber] = useState(works?.initialNumber);
  const narrow = useMatches({ base: true, sm: false });
  // 列表刷新后当前作品可能不在了, 退回第一部.
  const workAt = Math.max(works?.items.findIndex((w) => w.number === workNumber) ?? 0, 0);
  const work = works?.items[workAt];
  const images = work?.images ?? plainImages;
  const workCount = works?.items.length ?? 0;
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
  // 原尺寸查看: 纵向长图 / 大图缩进视口后看不清, 切到原尺寸并可滚动, 再切回适应窗口.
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

  // 换作品从它的第一张 (封面) 看起.
  const goWork = (step: number) => {
    if (!works || workCount < 2) return;
    const next = works.items[(workAt + step + workCount) % workCount];
    setWorkNumber(next?.number);
    setIndex(0);
  };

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
  const [failedSrc, setFailedSrc] = useState<string | null>(null); // (fork) 大图加载失败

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
  // 看图期间整页不允许出现选区: user-select 挡不住的途径 (连点穿到下层、全选等) 也会把图盖蓝, 一出现就清掉;
  // 清掉之前那一瞬也不显示选区颜色 (global.css 的 NO_SELECTION_CLASS).
  const [opener] = useState(() => document.activeElement);
  useEffect(() => {
    const root = document.documentElement;
    const clearSelection = () => {
      const selection = window.getSelection();
      if (selection != null && selection.type === "Range") selection.removeAllRanges();
    };
    const blockSelectStart = (event: Event) => event.preventDefault();
    root.classList.add(NO_SELECTION_CLASS);
    clearSelection();
    document.addEventListener("selectstart", blockSelectStart, true);
    document.addEventListener("selectionchange", clearSelection);
    return () => {
      root.classList.remove(NO_SELECTION_CLASS);
      document.removeEventListener("selectstart", blockSelectStart, true);
      document.removeEventListener("selectionchange", clearSelection);
      if (opener instanceof HTMLElement && opener.isConnected) {
        opener.focus({ preventScroll: true });
      }
    };
  }, [opener]);

  // 上下键在原尺寸下留给滚动. 有作品组时上下键与翻页键换作品.
  const vertical = (step: number) => () => {
    if (zoomed) return;
    if (works) goWork(step);
    else goTo(step);
  };
  useHotkeys([
    ["ArrowLeft", () => goTo(-1)],
    ["ArrowRight", () => goTo(1)],
    ["ArrowUp", vertical(-1)],
    ["ArrowDown", vertical(1)],
    ...(works
      ? ([
          ["PageUp", vertical(-1)],
          ["PageDown", vertical(1)],
        ] satisfies Array<[string, () => void]>)
      : []),
  ]);

  if (images.length === 0 || !src) return null;

  const multi = images.length > 1;
  // 有作品组时给两侧 (窄屏是底部) 的按钮让出位置.
  const fitWidth = works && !narrow ? "calc(100vw - 288px)" : "90vw";
  const fitHeight =
    works && narrow ? "calc(var(--amane-vh) - 160px)" : "calc(var(--amane-vh) * 0.9)";
  // 与下方适应窗口的上限同一口径: 原图比它大才有放大的意义.
  const maxFitWidth = works && !narrow ? window.innerWidth - 288 : window.innerWidth * 0.9;
  const maxFitHeight = works && narrow ? window.innerHeight - 160 : window.innerHeight * 0.9;
  const canZoom = resolution != null && (resolution.w > maxFitWidth || resolution.h > maxFitHeight);

  const groupButton = (
    side: "left" | "right",
    place: "outer" | "inner",
    label: string,
    step: () => void,
    icon: ReactNode,
  ) => {
    const offset = GROUP_BUTTON[narrow ? "narrow" : "wide"][place];
    return (
      <HintedActionIcon
        label={label}
        variant="subtle"
        color="gray"
        size="xl"
        pos="absolute"
        style={{
          zIndex: 1,
          [side]: offset,
          ...(narrow ? { bottom: 16 } : { top: "50%", transform: "translateY(-50%)" }),
        }}
        onMouseDown={keepFocus}
        onClick={(e) => {
          e.stopPropagation();
          step();
        }}
      >
        {icon}
      </HintedActionIcon>
    );
  };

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
        // 按下就不开始选择 (也不让 Modal 当成 click-outside); click 与滑动的 pointer 事件照常.
        onMouseDown={(e) => {
          e.stopPropagation();
          e.preventDefault();
        }}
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
          onClick={(e) => {
            e.stopPropagation();
            onClose();
          }}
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
          {work && (
            <Text size="sm" c="gray.3" ff="monospace">
              {work.number}
            </Text>
          )}
          <Text size="sm" c="dimmed">
            {work
              ? t("lightbox.position", { index: index + 1, total: images.length })
              : `${index + 1} / ${images.length}`}
          </Text>
          {resolution && !(work && narrow) && (
            <Text size="sm" c="gray.5">
              {resolution.w} × {resolution.h}
            </Text>
          )}
          {canZoom && (
            <HintedActionIcon
              label={zoomed ? t("lightbox.fitWindow") : t("lightbox.actualSize")}
              variant="subtle"
              color="gray"
              size="md"
              onMouseDown={keepFocus}
              onClick={(e) => {
                e.stopPropagation();
                setZoomed((z) => !z);
              }}
            >
              {zoomed ? <IconZoomOut size={18} /> : <IconZoomIn size={18} />}
            </HintedActionIcon>
          )}
        </Group>

        {works && workCount > 1 && (
          <>
            {groupButton(
              "left",
              "outer",
              t("lightbox.prevWork"),
              () => goWork(-1),
              <IconChevronsLeft size={28} />,
            )}
            {groupButton(
              "right",
              "outer",
              t("lightbox.nextWork"),
              () => goWork(1),
              <IconChevronsRight size={28} />,
            )}
          </>
        )}
        {works && multi && (
          <>
            {groupButton(
              "left",
              "inner",
              t("lightbox.prevStill"),
              () => goTo(-1),
              <IconChevronLeft size={28} />,
            )}
            {groupButton(
              "right",
              "inner",
              t("lightbox.nextStill"),
              () => goTo(1),
              <IconChevronRight size={28} />,
            )}
          </>
        )}

        {!works && multi && (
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

        {!works && multi && (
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
          p="xl"
          style={
            zoomed
              ? { display: "flex", overflow: "auto" }
              : {
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  // 图外的黑底不接点击, 落到根节点关闭.
                  pointerEvents: "none",
                }
          }
        >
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
          {queuedSrc !== null && failedSrc === queuedSrc && (
            <Text size="sm" c="gray.4" style={{ margin: "auto" }}>
              {t("imageNotFound")}
            </Text>
          )}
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
                    maxHeight: fitHeight,
                    maxWidth: fitWidth,
                    objectFit: "contain",
                  }),
              pointerEvents: "auto",
              opacity: loading ? 0 : 1,
              display: failedSrc === queuedSrc && queuedSrc !== null ? "none" : undefined,
              transition: "opacity 150ms ease",
              userSelect: "none",
              WebkitUserSelect: "none",
            }}
            onDragStart={(e) => e.preventDefault()}
            onMouseDown={(e) => e.preventDefault()}
            // (fork, Q585) 再点一下图就关闭 (用户 12-18).
            onClick={(e) => {
              e.stopPropagation();
              if (!zoomed) onClose(); // 原尺寸下点图不关 (要滚动着看)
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
              setFailedSrc(queuedSrc);
              setResolution(null);
              setLoading(false);
            }}
          />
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
  /**
   * (fork) 只显示能加载的图: 加载中的不占位, 加载失败的不出框, 看图层也只翻这些.
   * 不传时失败的图显示「未找到图片」.
   */
  hideFailed?: boolean;
  /** (fork) 显示出来的图数有变化时报给调用方 (标题写「可用/总数」). */
  onShownChange?: (shown: number) => void;
}

/** Thumbnail strip that opens FanartLightbox on click. */
export function FanartStrip({
  images,
  maxVisible,
  thumbStyle,
  onThumbClick,
  empty = null,
  hideFailed = false,
  onShownChange,
}: ThumbStripProps) {
  const { t } = useTranslation("common");
  const [opened, { open, close }] = useDisclosure(false);
  const [start, setStart] = useState(0);
  // 加载失败的图 (上游下架只剩占位图等): 显示「未找到图片」而不是破图 (Q201); hideFailed 时不出框.
  const [failed, setFailed] = useState<ReadonlySet<string>>(() => new Set());
  const [loaded, setLoaded] = useState<ReadonlySet<string>>(() => new Set());

  // 能显示的图: hideFailed 时只算加载成功的, 原有顺序不变.
  const entries = images.map((url, index) => ({ url, index }));
  const usable = hideFailed ? entries.filter((e) => loaded.has(e.url)) : entries;
  const pending = hideFailed ? entries.filter((e) => !loaded.has(e.url) && !failed.has(e.url)) : [];
  const shownCount = hideFailed ? usable.length : images.filter((url) => !failed.has(url)).length;
  useEffect(() => {
    onShownChange?.(shownCount);
  }, [shownCount, onShownChange]);

  if (images.length === 0) return empty;
  if (usable.length === 0 && pending.length === 0) return empty;

  const limit = maxVisible ?? usable.length;
  const shown = usable.slice(0, limit);
  const rest = usable.length - shown.length;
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

  const markLoaded = (url: string) => {
    if (hideFailed && !loaded.has(url)) setLoaded((prev) => new Set(prev).add(url));
  };
  const markFailed = (url: string) => setFailed((prev) => new Set(prev).add(url));

  return (
    <>
      <Group gap={4} wrap="wrap">
        {/* (fork) hideFailed: 还没加载完的图不占位, 叠在原地隐形加载 (仍要在视口附近才开始取). */}
        {pending.map(({ url, index }) => (
          <ProxyImage
            key={`pending-${url}-${index}`}
            src={proxyImageUrl(url) ?? url}
            alt=""
            aria-hidden
            referrerPolicy="no-referrer"
            style={{ ...size, position: "absolute", visibility: "hidden", pointerEvents: "none" }}
            placeholder={null}
            onLoad={() => markLoaded(url)}
            onError={() => markFailed(url)}
          />
        ))}
        {shown.map(({ url, index }, i) => (
          <Box
            key={`${url}-${index}`}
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
                onLoad={() => markLoaded(url)}
                onError={() => markFailed(url)}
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
      {opened && (
        <FanartLightbox images={usable.map((e) => e.url)} initialIndex={start} onClose={close} />
      )}
    </>
  );
}
