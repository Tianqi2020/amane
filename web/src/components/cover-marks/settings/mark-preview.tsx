// (fork) 封面标记的大预览: 点一下选中, 按住拖到八个位置之一. 用指针事件而不是 HTML5 拖放: 后者在触屏上不工作.
import { Portal } from "@mantine/core";
import { type PointerEvent, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { CoverMarkPosition } from "@/client/types.gen";
import {
  BOTTOM_POSITIONS,
  type CoverMarkKey,
  type CoverSurface,
  TOP_POSITIONS,
} from "@/lib/cover-marks/registry";
import type { ResolvedMark } from "@/lib/cover-marks/resolve";
import { CoverMarkChip } from "../cover-mark-chip";
import { CoverMarkBands } from "../cover-marks";
import classes from "./cover-mark-settings.module.css";
import { SampleCover } from "./sample-cover";

/** 移动超过这么多才算拖, 否则是点选. */
const DRAG_START_PX = 5;

interface Drag {
  mark: ResolvedMark;
  /** 按下的位置. */
  from: { x: number; y: number };
  at: { x: number; y: number };
  moving: boolean;
  over: CoverMarkPosition | null;
}

export function MarkPreview({
  surface,
  marks,
  current,
  image,
  onPick,
  onMove,
}: {
  surface: CoverSurface;
  /** 预览里要显示的标记, 已排好先后. */
  marks: readonly ResolvedMark[];
  current: CoverMarkKey;
  image: string | undefined;
  onPick: (key: CoverMarkKey) => void;
  onMove: (key: CoverMarkKey, position: CoverMarkPosition) => void;
}) {
  const { t } = useTranslation("coverMarks");
  const zones = useRef(new Map<CoverMarkPosition, HTMLElement>());
  const [drag, setDrag] = useState<Drag | null>(null);

  const zoneAt = (x: number, y: number): CoverMarkPosition | null => {
    for (const [position, element] of zones.current) {
      const box = element.getBoundingClientRect();
      if (x >= box.left && x <= box.right && y >= box.top && y <= box.bottom) return position;
    }
    return null;
  };
  const zone = (position: CoverMarkPosition) => (
    <div
      key={position}
      ref={(element) => {
        if (element) zones.current.set(position, element);
        else zones.current.delete(position);
      }}
      className={classes.zone}
      data-zone={position}
      data-over={drag?.over === position || undefined}
    />
  );

  const start = (mark: ResolvedMark) => (event: PointerEvent<HTMLSpanElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    event.currentTarget.focus({ preventScroll: true });
    event.currentTarget.setPointerCapture(event.pointerId);
    const at = { x: event.clientX, y: event.clientY };
    setDrag({ mark, from: at, at, moving: false, over: null });
    onPick(mark.key);
  };
  const move = (event: PointerEvent<HTMLSpanElement>) => {
    if (drag === null) return;
    const at = { x: event.clientX, y: event.clientY };
    const far = Math.hypot(at.x - drag.from.x, at.y - drag.from.y) >= DRAG_START_PX;
    const moving = drag.moving || far;
    setDrag({ ...drag, at, moving, over: moving ? zoneAt(at.x, at.y) : null });
  };
  const drop = (event: PointerEvent<HTMLSpanElement>) => {
    if (drag === null) return;
    const over = drag.moving ? zoneAt(event.clientX, event.clientY) : null;
    setDrag(null);
    if (over !== null && over !== drag.mark.style.position) onMove(drag.mark.key, over);
  };

  const label = (mark: ResolvedMark) => t(`marks.${mark.key}.sample`);
  return (
    <SampleCover surface={surface} image={image}>
      <CoverMarkBands
        marks={marks}
        render={(mark) => (
          <CoverMarkChip
            key={mark.key}
            inert
            mark={mark}
            content={{ label: label(mark) }}
            className={classes.handle}
            role="button"
            tabIndex={0}
            aria-label={t(`marks.${mark.key}.name`)}
            aria-pressed={mark.key === current}
            data-current={mark.key === current || undefined}
            data-dragging={(drag?.moving && drag.mark.key === mark.key) || undefined}
            onPointerDown={start(mark)}
            onPointerMove={move}
            onPointerUp={drop}
            onPointerCancel={() => setDrag(null)}
            onKeyDown={(event) => {
              if (event.key !== "Enter" && event.key !== " ") return;
              event.preventDefault();
              onPick(mark.key);
            }}
          />
        )}
      />
      {drag?.moving && (
        <>
          <div className={classes.zones}>
            {TOP_POSITIONS.map(zone)}
            <div className={classes.gap} />
            {BOTTOM_POSITIONS.map(zone)}
          </div>
          <Portal>
            <div className={classes.ghost} style={{ left: drag.at.x, top: drag.at.y }}>
              <CoverMarkChip inert mark={drag.mark} content={{ label: label(drag.mark) }} />
            </div>
          </Portal>
        </>
      )}
    </SampleCover>
  );
}
