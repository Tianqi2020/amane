import { type RefObject, useEffect } from "react";

/**
 * (fork) 地址指到某一行时把它滚到眼前; `target` 为 null 表示不是它, 值变了再滚一次.
 * 等一帧再滚: 同一次换页里, 路由的回顶排在组件的副作用之后, 立即滚会被盖掉.
 */
export function useScrollToTarget(ref: RefObject<Element | null>, target: string | null): void {
  useEffect(() => {
    if (target === null) return;
    const frame = requestAnimationFrame(() => ref.current?.scrollIntoView({ block: "center" }));
    return () => cancelAnimationFrame(frame);
  }, [ref, target]);
}
