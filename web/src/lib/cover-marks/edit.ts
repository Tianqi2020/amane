// (fork) 封面标记的改动: 输入当前设置, 给出新的设置列表. 列表里只有与默认不同的项, 改回默认值的项自动拿掉.
import type { CoverMarkPosition, CoverMarkStyle } from "@/client/types.gen";
import type { CoverMarkKey, CoverSurface, MarkStyle } from "./registry";
import {
  type ColorScheme,
  defaultStyle,
  type MarkOverrides,
  type ResolvedMark,
  resolveMarks,
} from "./resolve";
import { cornerOf, cornerSlots, type MarkSlot } from "./slots";

export type MarkPatch = Partial<MarkStyle> & { order?: number };

const FIELDS = [
  "visible",
  "position",
  "content",
  "size",
  "font",
  "bold",
  "text_color",
  "icon_color",
  "background",
  "opacity",
] as const satisfies readonly (keyof MarkStyle)[];

function surfaceOf(key: CoverMarkKey): CoverSurface {
  // 键的第一段就是封面种类 (见 `CoverMarkKey`).
  return key.slice(0, key.indexOf(".")) as CoverSurface;
}

function find(overrides: MarkOverrides, key: CoverMarkKey, scheme: ColorScheme): ResolvedMark {
  const mark = resolveMarks(surfaceOf(key), overrides, scheme).find((item) => item.key === key);
  if (mark === undefined) throw new Error(`unknown cover mark: ${key}`);
  return mark;
}

/** 一条设置去掉与默认相同的项; 全都相同时为 null. */
function compact(
  entry: CoverMarkStyle,
  mark: ResolvedMark,
  scheme: ColorScheme,
): CoverMarkStyle | null {
  const base = defaultStyle(mark.def, scheme, entry.background);
  const kept: Record<string, unknown> = {};
  for (const field of FIELDS) {
    const value = entry[field];
    if (value != null && value !== base[field]) kept[field] = value;
  }
  // 先后只在挪过时才有: 换了位置要记, 留在原位置时记的就是用户排的先后.
  if (entry.order != null) {
    kept.order = entry.order;
    // 换过默认位置的标记: 带先后的记录必须写明位置, 否则会被当成旧设置放回以前的角.
    if (mark.def.legacyPosition) kept.position = entry.position ?? mark.style.position;
  }
  return Object.keys(kept).length === 0 ? null : { ...kept, id: entry.id };
}

export function setMark(
  overrides: MarkOverrides,
  key: CoverMarkKey,
  patch: MarkPatch,
  scheme: ColorScheme,
): CoverMarkStyle[] {
  const mark = find(overrides, key, scheme);
  const current = overrides.find((item) => item.id === key);
  const next = compact({ ...current, ...patch, id: key }, mark, scheme);
  const rest = overrides.filter((item) => item.id !== key);
  return next === null ? rest : [...rest, next];
}

/** 还原一个标记. */
export function resetMark(overrides: MarkOverrides, key: CoverMarkKey): CoverMarkStyle[] {
  return overrides.filter((item) => item.id !== key);
}

/** 移到别的位置, 排在那里已有的标记后面; 移回默认位置时连先后一起还原. */
export function moveMark(
  overrides: MarkOverrides,
  key: CoverMarkKey,
  position: CoverMarkPosition,
  scheme: ColorScheme,
): CoverMarkStyle[] {
  const mark = find(overrides, key, scheme);
  if (mark.style.position === position) return [...overrides];
  if (position === mark.def.defaults.position) {
    const { order: _order, ...entry } = overrides.find((item) => item.id === key) ?? { id: key };
    const rest = overrides.filter((item) => item.id !== key);
    return setMark([...rest, entry], key, { position }, scheme);
  }
  const there = marksAt(overrides, surfaceOf(key), position, scheme);
  const last = there.at(-1);
  return setMark(overrides, key, { position, order: last ? last.order + 10 : 10 }, scheme);
}

/** 某个位置上的标记, 含不显示的. */
export function marksAt(
  overrides: MarkOverrides,
  surface: CoverSurface,
  position: CoverMarkPosition,
  scheme: ColorScheme,
): ResolvedMark[] {
  return resolveMarks(surface, overrides, scheme).filter((m) => m.style.position === position);
}

/** 这个标记所在的角里的行 (含不显示的), 以及它在第几行. */
export function slotsAround(
  overrides: MarkOverrides,
  key: CoverMarkKey,
  scheme: ColorScheme,
): { slots: MarkSlot[]; at: number } {
  const mark = find(overrides, key, scheme);
  const marks = resolveMarks(surfaceOf(key), overrides, scheme);
  const slots = cornerSlots(marks, cornerOf(mark.style.position));
  return { slots, at: slots.findIndex((slot) => slot.marks.some((item) => item.key === key)) };
}

/** 在角里往外 (-1) 或往里 (1) 挪一行, 共用一行的一起挪; 已在头尾时返回 null. */
export function shiftMark(
  overrides: MarkOverrides,
  key: CoverMarkKey,
  step: -1 | 1,
  scheme: ColorScheme,
): CoverMarkStyle[] | null {
  const { slots, at } = slotsAround(overrides, key, scheme);
  const mine = slots[at];
  const target = slots[at + step];
  if (target === undefined) return null;
  // 排到那一行的另一侧; 那一行在另一个位置时一起换过去.
  const peers = slots.filter((slot) => slot !== mine && slot.position === target.position);
  const next = peers.indexOf(target) + (step > 0 ? 1 : 0);
  const before = peers[next - 1]?.marks[0];
  const after = peers[next]?.marks[0];
  const order =
    before && after
      ? (before.order + after.order) / 2
      : before
        ? before.order + 10
        : (after?.order ?? 20) - 10;
  return mine.marks.reduce<CoverMarkStyle[]>(
    (list, mark) => setMark(list, mark.key, { position: target.position, order }, scheme),
    [...overrides],
  );
}

/** 把一组样子用到这种封面的全部标记上. */
export function applyToSurface(
  overrides: MarkOverrides,
  surface: CoverSurface,
  patch: MarkPatch,
  scheme: ColorScheme,
): CoverMarkStyle[] {
  return resolveMarks(surface, overrides, scheme).reduce<CoverMarkStyle[]>(
    (list, mark) => setMark(list, mark.key, patch, scheme),
    [...overrides],
  );
}
