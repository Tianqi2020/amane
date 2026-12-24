// (fork) 封面上的标记: 卡片只给内容, 显示与否、位置、先后和样子都按登记表与用户设置.
import type { ReactNode } from "react";
import type { CoverMarkPosition } from "@/client/types.gen";
import { useCoverMarks } from "@/hooks/use-cover-marks";
import {
  BOTTOM_POSITIONS,
  type CoverMarkId,
  type CoverSurface,
  TOP_POSITIONS,
} from "@/lib/cover-marks/registry";
import type { ResolvedMark } from "@/lib/cover-marks/resolve";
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
  topLeftInset = 0,
}: {
  surface: S;
  marks: CoverMarkContents<S>;
  /** 左上角让出的高度: 选择模式的勾选框或删除按钮在那里, 标记排到它下面. */
  topLeftInset?: number;
}) {
  const resolved = useCoverMarks(surface);
  const contents: Partial<Record<string, MarkContent | null | false>> = marks;
  return (
    <CoverMarkBands
      marks={resolved.filter((mark) => mark.style.visible && contents[mark.def.id])}
      topLeftInset={topLeftInset}
      render={(mark) => {
        const content = contents[mark.def.id];
        return content ? <CoverMarkChip key={mark.key} mark={mark} content={content} /> : null;
      }}
    />
  );
}

/** 把排好先后的标记放进八个位置; 设置页的预览共用. */
export function CoverMarkBands({
  marks,
  render,
  topLeftInset = 0,
}: {
  marks: readonly ResolvedMark[];
  render: (mark: ResolvedMark) => ReactNode;
  topLeftInset?: number;
}) {
  if (marks.length === 0) return null;
  const at = (position: CoverMarkPosition) =>
    marks.filter((mark) => mark.style.position === position);
  // 每条横带两行, 从外到内; 空行不占地方.
  const rows = (
    pairs: readonly (readonly [left: CoverMarkPosition, right: CoverMarkPosition])[],
    inset: number,
  ) =>
    pairs
      .map(([left, right]) => ({ id: left, left: at(left), right: at(right) }))
      .filter((row) => row.left.length + row.right.length > 0)
      .map((row, index) => (
        <div key={row.id} className={classes.row}>
          <div
            className={`${classes.cell} ${classes.left}`}
            style={
              index === 0 && inset > 0
                ? { paddingBlockStart: row.left.length > 0 ? inset : 0, minWidth: inset }
                : undefined
            }
          >
            {row.left.map(render)}
          </div>
          <div className={`${classes.cell} ${classes.end}`}>{row.right.map(render)}</div>
        </div>
      ));
  const [topLeft, topRight, topLeft2, topRight2] = TOP_POSITIONS;
  const [bottomLeft2, bottomRight2, bottomLeft, bottomRight] = BOTTOM_POSITIONS;
  return (
    <>
      <div className={`${classes.band} ${classes.top}`}>
        {rows(
          [
            [topLeft, topRight],
            [topLeft2, topRight2],
          ],
          topLeftInset,
        )}
      </div>
      <div className={`${classes.band} ${classes.bottom}`}>
        {rows(
          [
            [bottomLeft, bottomRight],
            [bottomLeft2, bottomRight2],
          ],
          0,
        )}
      </div>
    </>
  );
}
