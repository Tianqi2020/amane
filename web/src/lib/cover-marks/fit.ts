// (fork) 矮封面上标记整体缩小: 位置仍是固定的行, 只按比例缩字、图标、底色块、行高与行距, 直到上下两条带不相撞.
// 缩到最小字号还放不下: 先把行距收到 `TIGHT_GAP`, 再放不下才去掉最靠里的行.

/** 缩小时字号的下限 (px): 再小就认不出字了; 7.5 时默认的影片标记在手机两列的横版卡 (高约 109px) 上按原行距还排得下. */
export const MIN_FONT_PX = 7.5;
/** 带与封面边缘的距离和行距 (px), 与 cover-marks.module.css 一致. */
const EDGE = 6;
const GAP = 4;
/** 挤不下时的行距: 电脑演员页的横版卡 (高约 100px) 靠它排下默认的全部影片标记. */
const TIGHT_GAP = 1;

export interface BandRows {
  /** 从边往里每一行的高度 (px, 不缩小时). */
  heights: readonly number[];
  /** 左右两列各占到第几行. */
  left: number;
  right: number;
}

export interface MarkFit {
  scale: number;
  /** 行距 (px, 缩放前). */
  gap: number;
  /** 上下两条带各显示前几行; 收窄行距、缩到最小还放不下时, 最靠里的行不显示. */
  top: number;
  bottom: number;
}

function extent(band: BandRows, rows: number, side: number, gap: number): number {
  const count = Math.min(rows, side);
  const sum = band.heights.slice(0, count).reduce((total, height) => total + height, 0);
  return count === 0 ? 0 : sum + gap * (count - 1);
}

/** 上下两条带合起来要的高度: 只有同一列的会相撞, 取较高的一列. */
function needed(
  top: BandRows,
  bottom: BandRows,
  topRows: number,
  bottomRows: number,
  gap: number,
): number {
  return Math.max(
    ...(["left", "right"] as const).map((side) => {
      const above = extent(top, topRows, top[side], gap);
      const below = extent(bottom, bottomRows, bottom[side], gap);
      return above + below + (above > 0 && below > 0 ? gap : 0);
    }),
  );
}

export function fitMarks({
  height,
  inset,
  minFont,
  top,
  bottom,
}: {
  /** 封面的高度; 还没量到 (0) 时不缩. */
  height: number;
  /** 上方另外让出的高度 (选择模式的勾选框), 不跟着缩. */
  inset: number;
  /** 参与排版的标记里最小的字号. */
  minFont: number;
  top: BandRows;
  bottom: BandRows;
}): MarkFit {
  let topRows = top.heights.length;
  let bottomRows = bottom.heights.length;
  const full = { scale: 1, gap: GAP, top: topRows, bottom: bottomRows };
  const room = Math.max(0, height - 2 * EDGE - inset);
  if (height <= 0 || needed(top, bottom, topRows, bottomRows, GAP) <= room) return full;
  const min = Math.min(1, MIN_FONT_PX / minFont);
  for (const gap of [GAP, TIGHT_GAP]) {
    const scale = Math.min(1, room / needed(top, bottom, topRows, bottomRows, gap));
    if (scale >= min) return { ...full, scale, gap };
  }
  // 仍放不下: 从行数多的那条带去掉最靠里的一行, 一样多时去上面的.
  while (
    topRows + bottomRows > 0 &&
    needed(top, bottom, topRows, bottomRows, TIGHT_GAP) * min > room
  ) {
    if (topRows >= bottomRows) topRows--;
    else bottomRows--;
  }
  return { scale: min, gap: TIGHT_GAP, top: topRows, bottom: bottomRows };
}
