// (fork) 封面标记的行: 每个角从外到里排成一列, 一个标记 (或同一 `slot` 的几个) 固定占一行.
// 行和行高只由设置决定, 与这张卡有哪些内容无关, 所以每种标记在所有卡片上都在同一处.
import type { CoverMarkPosition } from "@/client/types.gen";
import { CORNERS } from "./registry";
import type { ResolvedMark } from "./resolve";

export interface MarkSlot {
  id: string;
  position: CoverMarkPosition;
  marks: ResolvedMark[];
}

/** 这个位置所在的角的两个位置. */
export function cornerOf(position: CoverMarkPosition): readonly CoverMarkPosition[] {
  const corners: readonly (readonly CoverMarkPosition[])[] = Object.values(CORNERS);
  return corners.find((corner) => corner.includes(position)) ?? [position];
}

/** 一个角里的行, 从外到里; `marks` 要已按先后排好. */
export function cornerSlots(
  marks: readonly ResolvedMark[],
  corner: readonly CoverMarkPosition[],
): MarkSlot[] {
  return corner.flatMap((position) => {
    const slots = new Map<string, ResolvedMark[]>();
    for (const mark of marks) {
      if (mark.style.position !== position) continue;
      const id = mark.def.slot ?? mark.def.id;
      slots.set(id, [...(slots.get(id) ?? []), mark]);
    }
    return [...slots].map(([id, members]) => ({ id, position, marks: members }));
  });
}

/** 相对字号的高度: 上下留白加一行字, 见 resolve.ts 的 `SHAPE`. */
const HEIGHT = { chip: 1.5, badge: 1.8 } as const;

export function slotHeight(slot: MarkSlot): string {
  const px = Math.max(...slot.marks.map((mark) => mark.style.size * HEIGHT[mark.def.shape]));
  return `${px / 16}rem`;
}
