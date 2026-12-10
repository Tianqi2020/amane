import { useState } from "react";

/**
 * 累积见过的条目: 多选跨页保留 id, 但批量动作需要这些 id 对应的条目 (番号、标题、状态).
 * 条目对象被新数据替换时取新值; 用「渲染期间调整 state」更新, 不读写 ref.
 */
export function useSeenItems<T extends { id: number }>(
  items: readonly T[],
): ReadonlyMap<number, T> {
  const [seen, setSeen] = useState<ReadonlyMap<number, T>>(new Map());
  if (items.some((item) => seen.get(item.id) !== item)) {
    const next = new Map(seen);
    for (const item of items) next.set(item.id, item);
    setSeen(next);
  }
  return seen;
}
