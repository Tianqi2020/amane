/** 一个维度: 名字与可取的值; 值的 `label` 用于测试标题, `value` 交给调用方拼条件. */
export interface Dimension<V> {
  name: string;
  values: readonly { label: string; value: V }[];
}

export type Combination<V> = Record<string, { label: string; value: V }>;

/** 每个维度取了第几个值, 顺序同维度数组; undefined 为还没定. */
type Picks = (number | undefined)[];

/** `size` 个维度下标的全部取法 (升序). */
function subsets(indexes: readonly number[], size: number): number[][] {
  if (size === 0) return [[]];
  return indexes.flatMap((index, at) =>
    subsets(indexes.slice(at + 1), size - 1).map((rest) => [index, ...rest]),
  );
}

function tupleKey(dims: readonly number[], picks: Picks): string {
  return dims.map((dim) => `${dim}=${picks[dim]}`).join("|");
}

function allTuples<V>(dimensions: readonly Dimension<V>[], strength: number): Set<string> {
  const keys = new Set<string>();
  const all = dimensions.map((_, index) => index);
  for (const dims of subsets(all, strength)) {
    let rows: Picks[] = [[]];
    for (const dim of dims) {
      const values = dimensions[dim]?.values ?? [];
      rows = rows.flatMap((row) =>
        values.map((_, value) => {
          const next = [...row];
          next[dim] = value;
          return next;
        }),
      );
    }
    for (const row of rows) keys.add(tupleKey(dims, row));
  }
  return keys;
}

/**
 * 组合覆盖: 任意 `strength` 个维度的任意一组取值至少同时出现在一个组合里, 组合数远少于全排列
 * (2 为两两组合, 3 为三三组合). 贪心构造, 结果确定: 同样的输入总得到同样的组合, 测试标题稳定.
 *
 * 每个维度的第一个取值视为「不设条件」, 一个组合里设了条件的维度尽量不超过 `maxActive` 个:
 * 条件叠得太多时结果几乎都是空的, 「空等于空」测不出筛选算错.
 */
export function coveringCombinations<V>(
  dimensions: readonly Dimension<V>[],
  strength: number,
  maxActive: number,
): Combination<V>[] {
  const uncovered = allTuples(dimensions, strength);
  const out: Combination<V>[] = [];
  while (uncovered.size > 0) {
    const [seed] = uncovered;
    if (seed === undefined) break;
    const picks: Picks = dimensions.map(() => undefined);
    for (const part of seed.split("|")) {
      const [dim, value] = part.split("=");
      picks[Number(dim)] = Number(value);
    }
    dimensions.forEach((dimension, dim) => {
      if (picks[dim] !== undefined) return;
      const chosen = picks.flatMap((value, index) => (value === undefined ? [] : [index]));
      const active = picks.filter((value) => value !== undefined && value !== 0).length;
      const around = subsets(chosen, strength - 1).map((dims) =>
        [...dims, dim].toSorted((a, b) => a - b),
      );
      let best = 0;
      let bestGain = -1;
      dimension.values.forEach((_, value) => {
        if (value !== 0 && active >= maxActive) return;
        const trial = [...picks];
        trial[dim] = value;
        const gain = around.filter((dims) => uncovered.has(tupleKey(dims, trial))).length;
        if (gain > bestGain) {
          best = value;
          bestGain = gain;
        }
      });
      picks[dim] = best;
    });
    const all = dimensions.map((_, index) => index);
    for (const dims of subsets(all, strength)) uncovered.delete(tupleKey(dims, picks));
    const combination: Combination<V> = {};
    dimensions.forEach((dimension, dim) => {
      const picked = dimension.values[picks[dim] ?? 0];
      if (picked !== undefined) combination[dimension.name] = picked;
    });
    out.push(combination);
  }
  return out;
}

/** 校验用: 列出没被任何组合覆盖到的两两取值, 应当为空. */
export function missingPairs<V>(
  dimensions: readonly Dimension<V>[],
  combinations: readonly Combination<V>[],
): string[] {
  const missing: string[] = [];
  dimensions.forEach((a, i) => {
    for (const b of dimensions.slice(i + 1)) {
      for (const av of a.values) {
        for (const bv of b.values) {
          const hit = combinations.some(
            (c) => c[a.name]?.label === av.label && c[b.name]?.label === bv.label,
          );
          if (!hit) missing.push(`${a.name}=${av.label} × ${b.name}=${bv.label}`);
        }
      }
    }
  });
  return missing;
}
