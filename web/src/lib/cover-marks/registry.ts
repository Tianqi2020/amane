/**
 * (fork) 封面标记登记表: 每种封面上有哪些标记、默认放在哪、什么样子.
 *
 * 加一个标记: 在下面对应的封面里加一条, 在 `coverMarks.json` 的 `marks.<封面>.<id>` 写名称 / 示例 / 说明 (两种语言),
 * 再由卡片把内容交给 `components/cover-marks/cover-marks.tsx`. 位置、样子与用户的设置都不用管.
 * 每个标记在自己的角里固定占一行 (`lib/cover-marks/slots.ts`), 别的标记有没有都不挪. 不会同时出现的几个写同一个
 * `slot` 共用一行 (万一同时出现, 就在那一行里并排). 一个角里先排 `<角>` 的、再排 `<角>_2` 的, 同一位置里默认按登记的先后.
 * id 存进用户设置 (`ui.cover_marks`), 定了就不要改名; `slot` 名 (行名) 也存进用户设置, 定了同样不要改. 换默认位置时写上 `legacyPosition`, 旧设置才认得原来的角.
 */
import {
  IconAlertTriangle,
  IconArchive,
  IconBadgeHd,
  IconBlur,
  IconCalendar,
  IconClock,
  IconDroplet,
  IconEye,
  IconGenderFemale,
  IconGenderMale,
  IconLanguageOff,
  IconLink,
  IconLockOpen,
  IconMinus,
  IconMovie,
  IconRefresh,
  IconSearchOff,
  IconStack2,
  IconStar,
  IconSubtitles,
  IconUser,
  IconUserStar,
  IconView360,
  type TablerIcon,
} from "@tabler/icons-react";
import type { CoverMarkContent, CoverMarkFont, CoverMarkPosition } from "@/client/types.gen";

/** 颜色: `#rrggbb`、Mantine 色号 (`yellow.4`)、徽标实底色 (`teal.filled`, 深浅色取不同档), 或按底色取黑白 (`auto`). */
export type ColorToken = string;

export interface MarkStyle {
  visible: boolean;
  position: CoverMarkPosition;
  content: CoverMarkContent;
  /** 字号 (px); 图标与留白按它等比缩放. */
  size: number;
  font: CoverMarkFont;
  bold: boolean;
  text_color: ColorToken;
  icon_color: ColorToken;
  background: ColorToken;
  /** 底色的不透明度 (%). */
  opacity: number;
}

export interface CoverMarkDef {
  id: string;
  /** 没有图标的标记只有文字, 「内容」一项不显示. */
  icon?: TablerIcon;
  /** 图标实心. */
  filled?: boolean;
  /** `badge`: 与徽标同样的留白. */
  shape: "chip" | "badge";
  /** 同一位置里写同一个名字的共用一行: 只给不会同时出现的标记. */
  slot?: string;
  /** 以前的默认位置: 只记了先后、没记位置的旧设置按它放. */
  legacyPosition?: CoverMarkPosition;
  defaults: MarkStyle;
}

type SlotOptions = Pick<CoverMarkDef, "slot" | "legacyPosition">;

const CHIP: MarkStyle = {
  visible: true,
  position: "top_left",
  content: "both",
  size: 12,
  font: "interface",
  bold: true,
  text_color: "#ffffff",
  icon_color: "#ffffff",
  background: "#000000",
  opacity: 72,
};

function chip<const Id extends string>(
  id: Id,
  position: CoverMarkPosition,
  icon: TablerIcon | undefined,
  iconColor: ColorToken,
  {
    filled,
    slot,
    legacyPosition,
    ...style
  }: Partial<MarkStyle> & SlotOptions & { filled?: boolean } = {},
) {
  return {
    id,
    icon,
    filled,
    slot,
    legacyPosition,
    shape: "chip" as const,
    defaults: { ...CHIP, position, icon_color: iconColor, ...style },
  };
}

function badge<const Id extends string>(
  id: Id,
  color: ColorToken,
  {
    icon,
    slot,
    legacyPosition,
    ...style
  }: Partial<MarkStyle> & SlotOptions & { icon?: TablerIcon } = {},
) {
  return {
    id,
    icon,
    slot,
    legacyPosition,
    shape: "badge" as const,
    defaults: { ...CHIP, size: 10, background: color, opacity: 100, ...style },
  };
}

/** 实底上的字与图标按底色取黑或白. */
const AUTO = { text_color: "auto", icon_color: "auto" } as const;

export const COVER_MARKS = {
  movie: [
    chip("censored", "top_left", IconBlur, "gray.4", { slot: "mosaic" }),
    chip("uncensored", "top_left", IconEye, "red.4", { slot: "mosaic" }),
    chip("cracked", "top_left", IconLockOpen, "grape.3", { slot: "release_form" }),
    chip("leaked", "top_left", IconDroplet, "teal.3", { slot: "release_form" }),
    chip("performer_flag", "bottom_right_2", IconAlertTriangle, "yellow.4", {
      legacyPosition: "top_left_2",
    }),
    chip("compilation", "bottom_right_2", IconStack2, "violet.3", {
      legacyPosition: "top_left_2",
    }),
    chip("missing", "top_right_2", IconAlertTriangle, "yellow.4", {
      slot: "completeness",
      legacyPosition: "top_right",
    }),
    chip("source_none", "top_right_2", IconMinus, "gray.4", {
      slot: "completeness",
      legacyPosition: "top_right",
    }),
    chip("discarded", "top_right_2", IconArchive, "orange.4", { legacyPosition: "top_right" }),
    chip("vr", "top_right_2", IconView360, "violet.3", { legacyPosition: "top_right" }),
    chip("score", "top_right", IconStar, "yellow.4", { filled: true, slot: "rating" }),
    chip("my_score", "top_right", IconUserStar, "grape.3", { slot: "rating" }),
    chip("subtitle", "bottom_left_2", IconSubtitles, "yellow.4"),
    chip("age", "bottom_left_2", IconUser, "grape.3"),
    chip("definition", "bottom_left", IconBadgeHd, "blue.4", { font: "mono" }),
    chip("release", "bottom_right", IconCalendar, "cyan.3", { font: "mono" }),
  ],
  actor: [
    chip("female", "top_left", IconGenderFemale, "pink.3", { content: "icon", slot: "gender" }),
    chip("male", "top_left", IconGenderMale, "blue.3", { content: "icon", slot: "gender" }),
    chip("films", "top_right", IconMovie, "grape.3"),
    chip("overview_failed", "bottom_left", IconLanguageOff, "red.4"),
    chip("age", "bottom_right", IconCalendar, "cyan.3", { font: "mono" }),
  ],
  work: [
    badge("discarded", "red.filled", { slot: "state" }),
    badge("owned", "teal.filled", { slot: "state" }),
    badge("metadata_only", "blue.filled", { slot: "state" }),
    badge("missing", "red.filled", { slot: "state" }),
    badge("edition", "grape.filled", { position: "top_right", legacyPosition: "top_left" }),
    badge("download_pending", "blue.filled", { ...AUTO, icon: IconClock, slot: "download" }),
    badge("download_links", "teal.filled", { ...AUTO, icon: IconLink, slot: "download" }),
    badge("download_not_found", "yellow.filled", {
      ...AUTO,
      icon: IconSearchOff,
      slot: "download",
    }),
    badge("download_again", "blue.filled", { ...AUTO, icon: IconRefresh, slot: "download" }),
    badge("new", "yellow.filled", AUTO),
    badge("mgstage", "gray.filled", { position: "top_right", legacyPosition: "top_left" }),
    badge("stills", "dark.filled", { position: "bottom_right" }),
  ],
  facet: [
    chip("favorite", "top_left", IconStar, "yellow.4", { filled: true, content: "icon" }),
    chip("films", "bottom_right", undefined, "#ffffff"),
  ],
} as const satisfies Record<string, readonly CoverMarkDef[]>;

export type CoverSurface = keyof typeof COVER_MARKS;
export type CoverMarkId<S extends CoverSurface> = (typeof COVER_MARKS)[S][number]["id"];
/** 存进设置的写法: `<封面>.<id>`. */
export type CoverMarkKey = { [S in CoverSurface]: `${S}.${CoverMarkId<S>}` }[CoverSurface];

/** 设置页的先后. */
export const COVER_SURFACES = [
  "movie",
  "actor",
  "work",
  "facet",
] as const satisfies readonly CoverSurface[];

/** 封面图的宽高比, 设置页的预览用. */
export const SURFACE_RATIO: Record<CoverSurface, number> = {
  movie: 0.7,
  actor: 0.75,
  work: 3 / 2,
  facet: 0.7,
};

export const MARK_SIZE = { min: 8, max: 28 } as const;

/** 从上到下、从左到右; 与封面上的样子一致. */
export const TOP_POSITIONS = [
  "top_left",
  "top_right",
  "top_left_2",
  "top_right_2",
] as const satisfies readonly CoverMarkPosition[];
/** 一个角从外到里的两个位置. */
export const CORNERS = {
  top_left: ["top_left", "top_left_2"],
  top_right: ["top_right", "top_right_2"],
  bottom_left: ["bottom_left", "bottom_left_2"],
  bottom_right: ["bottom_right", "bottom_right_2"],
} as const satisfies Record<string, readonly CoverMarkPosition[]>;
export const BOTTOM_POSITIONS = [
  "bottom_left_2",
  "bottom_right_2",
  "bottom_left",
  "bottom_right",
] as const satisfies readonly CoverMarkPosition[];

/** 都是系统自带的字体, 不下载; 设备上没有时由浏览器换相近的. */
export const FONT_STACKS: Record<CoverMarkFont, string> = {
  interface: "inherit",
  mono: "var(--mantine-font-family-monospace)",
  hei: "SimHei, 'Heiti SC', 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif",
  song: "SimSun, 'Songti SC', 'Noto Serif CJK SC', serif",
  kai: "KaiTi, 'Kaiti SC', STKaiti, serif",
  round: "YouYuan, 'Yuanti SC', 'Hiragino Maru Gothic ProN', sans-serif",
};
