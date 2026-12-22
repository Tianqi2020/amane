// (fork) 影片详情页: 信息栏够长时剧照搬到两栏下面, 占整页宽.
import { useLayoutEffect, useState } from "react";

/** 剧照起点要比封面栏下沿 (图片按钮那一行) 再低这么多行, 才占整页宽 (用户 12-21 定). */
export const WIDE_STILLS_MIN_LINES = 3;

/** 行高读不出来 (``normal``) 时按这个像素算一行. */
const FALLBACK_LINE_PX = 24;

/**
 * 剧照是否占整页宽.
 *
 * ``anchorRef`` 挂在信息栏里剧照所在的位置: 剧照搬走后它仍留在信息栏末尾, 位置不随剧照放在哪里变, 判定不会来回跳.
 * 它的上沿比 ``coverRef`` (封面栏) 的下沿再低 ``WIDE_STILLS_MIN_LINES`` 行时, 剧照旁边已经没有封面栏, 判为占整页宽.
 * 两栏换行叠放 (窄屏) 时信息栏在封面栏下面, 同样判为整页宽, 与留在栏里一样宽.
 */
export function useWideStills() {
  const [cover, coverRef] = useState<HTMLElement | null>(null);
  const [anchor, anchorRef] = useState<HTMLElement | null>(null);
  const [wide, setWide] = useState(false);

  useLayoutEffect(() => {
    if (cover === null || anchor === null) return;
    const column = anchor.parentElement ?? anchor;
    const measure = () => {
      const line = Number.parseFloat(getComputedStyle(anchor).lineHeight);
      const margin = (Number.isFinite(line) ? line : FALLBACK_LINE_PX) * WIDE_STILLS_MIN_LINES;
      setWide(anchor.getBoundingClientRect().top >= cover.getBoundingClientRect().bottom + margin);
    };
    measure();
    // 封面图加载完、信息栏内容变化、窗口变宽变窄都会改两栏的高度.
    const observer = new ResizeObserver(measure);
    observer.observe(cover);
    observer.observe(column);
    return () => observer.disconnect();
  }, [cover, anchor]);

  // 两处有一处不在页面上 (没有剧照、还在加载) 时不量, 按留在栏里算.
  return { coverRef, anchorRef, wide: wide && cover !== null && anchor !== null };
}
