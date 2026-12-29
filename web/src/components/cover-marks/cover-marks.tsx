// (fork) 封面上的标记: 卡片只给内容, 显示与否、位置、先后和样子都按登记表与用户设置.
import { type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { useCoverMarks } from "@/hooks/use-cover-marks";
import { fitMarks } from "@/lib/cover-marks/fit";
import { type CoverMarkId, type CoverSurface, CORNERS } from "@/lib/cover-marks/registry";
import type { ResolvedMark } from "@/lib/cover-marks/resolve";
import { cornerSlots, type MarkSlot, slotHeight } from "@/lib/cover-marks/slots";
import { CoverMarkChip, type MarkContent } from "./cover-mark-chip";
import classes from "./cover-marks.module.css";

export type { MarkContent } from "./cover-mark-chip";

/** 一张封面要显示的标记; 不适用的标记给 null / false 或不写. */
export type CoverMarkContents<S extends CoverSurface> = {
  [Id in CoverMarkId<S>]?: MarkContent | null | false;
};

export function CoverMarks<S extends CoverSurface>({
  surface,
  marks,
  topInset = 0,
}: {
  surface: S;
  marks: CoverMarkContents<S>;
  /** 上方让出的高度: 选择模式的勾选框在左上角. 整墙卡片要一起给, 否则位置对不齐. */
  topInset?: number;
}) {
  const resolved = useCoverMarks(surface);
  const contents: Partial<Record<string, MarkContent | null | false>> = marks;
  // 没内容的标记也要占着它的行, 所以按设置里显示的全部标记排.
  const shown = resolved.filter((mark) => mark.style.visible);
  if (!shown.some((mark) => contents[mark.def.id])) return null;
  return (
    <CoverMarkBands
      marks={shown}
      topInset={topInset}
      render={(mark) => {
        const content = contents[mark.def.id];
        return content ? <CoverMarkChip key={mark.key} mark={mark} content={content} /> : null;
      }}
    />
  );
}

interface BandsProps {
  /** 要留位置的全部标记; 这张封面上没有的, `render` 给 null. */
  marks: readonly ResolvedMark[];
  render: (mark: ResolvedMark) => ReactNode;
  topInset?: number;
}

/** 把排好先后的标记放进四个角的固定行; 设置页的预览共用. */
export function CoverMarkBands({ marks, ...rest }: BandsProps) {
  return marks.length === 0 ? null : <Frame marks={marks} {...rest} />;
}

/** 左右两列从边往里的行, 和每一行的高度. */
function band(left: MarkSlot[], right: MarkSlot[]) {
  const heights = Array.from({ length: Math.max(left.length, right.length) }, (_, index) =>
    Math.max(...[left[index], right[index]].flatMap((slot) => (slot ? [slotHeight(slot)] : []))),
  );
  return { left: left.length, right: right.length, heights, slots: { left, right } };
}

/** 元素的布局高度 (不受 transform 影响), 画出来之前先量一次; 量不了的环境 (测试的 jsdom) 为 0. */
function useHeight() {
  const ref = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState(0);
  useLayoutEffect(() => {
    const element = ref.current;
    if (element === null) return;
    const measure = () => setHeight(element.clientHeight);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  return { ref, height };
}

/** 铺满封面的一层: 量出封面高度, 放不下时两条带整体缩小. */
function Frame({ marks, render, topInset = 0 }: BandsProps) {
  const { ref, height } = useHeight();
  const top = band(cornerSlots(marks, CORNERS.top_left), cornerSlots(marks, CORNERS.top_right));
  const bottom = band(
    cornerSlots(marks, CORNERS.bottom_left),
    cornerSlots(marks, CORNERS.bottom_right),
  );
  const fit = fitMarks({
    height,
    inset: topInset,
    minFont: Math.min(...marks.map((mark) => mark.style.size)),
    top,
    bottom,
  });
  // 缩小时先把带放宽, 缩完正好和封面一样宽.
  const scaled =
    fit.scale < 1
      ? {
          transform: `scale(${fit.scale})`,
          width: `calc((100% - 12px) / ${fit.scale})`,
          insetInlineEnd: "auto",
          gap: fit.gap,
        }
      : undefined;
  const cell = (slot: MarkSlot | undefined, end: boolean) => (
    <div
      className={`${classes.cell} ${end ? classes.end : classes.left}`}
      style={slot && { height: `${slotHeight(slot) / 16}rem` }}
      data-cover-slot={slot?.id}
    >
      {slot?.marks.map(render)}
    </div>
  );
  // 左右放进同一行, 横向不会交叠.
  const rows = ({ slots }: ReturnType<typeof band>, count: number) =>
    Array.from({ length: count }, (_, index) => (
      <div key={index} className={classes.row}>
        {cell(slots.left[index], false)}
        {cell(slots.right[index], true)}
      </div>
    ));
  return (
    <div ref={ref} className={classes.frame} data-cover-scale={fit.scale}>
      <div
        className={`${classes.band} ${classes.top}`}
        style={{ ...scaled, ...(topInset > 0 && { marginTop: topInset }) }}
      >
        {rows(top, fit.top)}
      </div>
      <div className={`${classes.band} ${classes.bottom}`} style={scaled}>
        {rows(bottom, fit.bottom)}
      </div>
    </div>
  );
}
