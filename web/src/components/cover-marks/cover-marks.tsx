// (fork) 封面上的标记: 卡片只给内容, 显示与否、位置、先后和样子都按登记表与用户设置.
import type { ReactNode } from "react";
import { useCoverMarks } from "@/hooks/use-cover-marks";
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

/** 把排好先后的标记放进四个角的固定行; 设置页的预览共用. */
export function CoverMarkBands({
  marks,
  render,
  topInset = 0,
}: {
  /** 要留位置的全部标记; 这张封面上没有的, `render` 给 null. */
  marks: readonly ResolvedMark[];
  render: (mark: ResolvedMark) => ReactNode;
  topInset?: number;
}) {
  if (marks.length === 0) return null;
  const cell = (slot: MarkSlot | undefined, end: boolean) => (
    <div
      className={`${classes.cell} ${end ? classes.end : classes.left}`}
      style={slot && { height: slotHeight(slot) }}
      data-cover-slot={slot?.id}
    >
      {slot?.marks.map(render)}
    </div>
  );
  // 左右同一行放进一个网格行, 横向不会交叠.
  const rows = (left: MarkSlot[], right: MarkSlot[]) =>
    Array.from({ length: Math.max(left.length, right.length) }, (_, index) => (
      <div key={index} className={classes.row}>
        {cell(left[index], false)}
        {cell(right[index], true)}
      </div>
    ));
  return (
    <>
      <div
        className={`${classes.band} ${classes.top}`}
        style={topInset > 0 ? { marginTop: topInset } : undefined}
      >
        {rows(cornerSlots(marks, CORNERS.top_left), cornerSlots(marks, CORNERS.top_right))}
      </div>
      <div className={`${classes.band} ${classes.bottom}`}>
        {rows(cornerSlots(marks, CORNERS.bottom_left), cornerSlots(marks, CORNERS.bottom_right))}
      </div>
    </>
  );
}
