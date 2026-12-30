// (fork) 封面标记: 默认值并上用户改过的项, 算出能直接用的颜色与样式. 纯函数, 结果按设置的引用缓存, 一墙卡片只算一次.
import { DEFAULT_THEME, isLightColor } from "@mantine/core";
import type { CSSProperties } from "react";
import type { CoverMarkStyle } from "@/client/types.gen";
import {
  COVER_MARKS,
  type ColorToken,
  type CoverMarkDef,
  type CoverMarkKey,
  type CoverSurface,
  FONT_STACKS,
  type MarkStyle,
} from "./registry";

export type ColorScheme = "light" | "dark";
export type MarkOverrides = readonly CoverMarkStyle[];

export const NO_OVERRIDES: MarkOverrides = [];

export interface ResolvedMark {
  key: CoverMarkKey;
  def: CoverMarkDef;
  /** 颜色已换成 `#rrggbb`. */
  style: MarkStyle;
  order: number;
  /** 行的名字: 同一位置里名字相同的共用一行. */
  slot: string;
  /** 与默认不同. */
  changed: boolean;
  /** 整枚标记与其中图标的样式. */
  chip: CSSProperties;
  icon: CSSProperties;
}

function hex(token: ColorToken, scheme: ColorScheme): string {
  if (token.startsWith("#")) return token;
  const [name, shade] = token.split(".");
  // 徽标的实底色: Mantine 浅色取第 6 档, 深色取第 8 档.
  const index = shade === "filled" ? (scheme === "dark" ? 8 : 6) : Number(shade);
  // 登记表里的名字都是 Mantine 自带的色; 写错时落到白色, 由 cover-marks 的测试挡住.
  const colors: Partial<Record<string, readonly string[]>> = DEFAULT_THEME.colors;
  return colors[name]?.[index] ?? "#ffffff";
}

/** 默认样式, 颜色已换成 `#rrggbb`. 颜色为 `auto` 时按底色 (改过的用改过的) 取黑或白. */
export function defaultStyle(
  def: CoverMarkDef,
  scheme: ColorScheme,
  background?: string | null,
): MarkStyle {
  const base = def.defaults;
  // 与 Mantine `autoContrast` 一致: 没改底色时深色主题也按浅色档判断.
  const contrast = isLightColor(
    background ?? hex(base.background, "light"),
    DEFAULT_THEME.luminanceThreshold,
  )
    ? "#000000"
    : "#ffffff";
  const color = (token: ColorToken) => (token === "auto" ? contrast : hex(token, scheme));
  return {
    ...base,
    background: hex(base.background, scheme),
    icon_color: color(base.icon_color),
    text_color: color(base.text_color),
  };
}

function rgba(color: string, opacity: number): string {
  if (opacity >= 100) return color;
  const channels = [1, 3, 5].map((at) => Number.parseInt(color.slice(at, at + 2), 16));
  return `rgba(${channels.join(", ")}, ${opacity / 100})`;
}

/** 相对字号的留白、图标与间距: `chip` 是半透明小条, `badge` 与 Mantine 小号徽标同大. */
const SHAPE = {
  chip: { padding: "0.25em 0.583em", gap: "0.333em", icon: { width: "1em", height: "1em" } },
  // 图标比字大, 负边距抵掉多出的高度: 有没有图标都一样高.
  badge: {
    padding: "0.4em 0.8em",
    gap: "0.5em",
    icon: { width: "1.2em", height: "1.2em", marginBlock: "-0.1em" },
  },
} as const;

/** 默认的行名: 登记表里共用一行的同一个名字, 其余各用自己的. */
export function defaultSlot(def: CoverMarkDef): string {
  return def.slot ?? def.id;
}

function resolveMark(
  surface: CoverSurface,
  def: CoverMarkDef,
  index: number,
  override: CoverMarkStyle | undefined,
  scheme: ColorScheme,
): ResolvedMark {
  const base = defaultStyle(def, scheme, override?.background);
  const style: MarkStyle = {
    visible: override?.visible ?? base.visible,
    // 只记了先后、没记位置的旧设置, 那个先后是在以前的默认位置里排的.
    position:
      override?.position ??
      (override?.order != null ? def.legacyPosition : undefined) ??
      base.position,
    // 没有图标的标记只能显示文字.
    content: def.icon ? (override?.content ?? base.content) : "text",
    size: override?.size ?? base.size,
    font: override?.font ?? base.font,
    bold: override?.bold ?? base.bold,
    text_color: override?.text_color ?? base.text_color,
    icon_color: override?.icon_color ?? base.icon_color,
    background: override?.background ?? base.background,
    opacity: override?.opacity ?? base.opacity,
  };
  const shape = SHAPE[def.shape];
  return {
    // 登记表的键就是封面种类, id 出自同一条, 拼起来必是登记过的键.
    key: `${surface}.${def.id}` as CoverMarkKey,
    def,
    style,
    order: override?.order ?? (index + 1) * 10,
    slot: override?.slot ?? defaultSlot(def),
    changed: override !== undefined,
    icon: { ...shape.icon, color: style.icon_color },
    chip: {
      fontSize: `${style.size / 16}rem`,
      fontFamily: FONT_STACKS[style.font],
      fontWeight: style.bold ? 700 : 400,
      letterSpacing: style.font === "mono" ? "0.025em" : undefined,
      color: style.text_color,
      background: rgba(style.background, style.opacity),
      padding: shape.padding,
      gap: shape.gap,
    },
  };
}

const CACHE = new WeakMap<MarkOverrides, Map<string, readonly ResolvedMark[]>>();

/** 一种封面的全部标记 (含不显示的), 按先后排好. */
export function resolveMarks(
  surface: CoverSurface,
  overrides: MarkOverrides,
  scheme: ColorScheme,
): readonly ResolvedMark[] {
  let bySurface = CACHE.get(overrides);
  if (bySurface === undefined) {
    bySurface = new Map();
    CACHE.set(overrides, bySurface);
  }
  const cacheKey = `${surface}/${scheme}`;
  const cached = bySurface.get(cacheKey);
  if (cached !== undefined) return cached;
  const byId = new Map(overrides.map((mark) => [mark.id, mark]));
  const defs: readonly CoverMarkDef[] = COVER_MARKS[surface];
  const marks = defs
    .map((def, index) => resolveMark(surface, def, index, byId.get(`${surface}.${def.id}`), scheme))
    .sort((a, b) => a.order - b.order);
  bySurface.set(cacheKey, marks);
  return marks;
}
