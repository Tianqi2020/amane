/**
 * (fork) 封面标记登记表: 每种封面上有哪些标记、默认放在哪、什么样子.
 *
 * 加一个标记: 在下面对应的封面里加一条, 在 `coverMarks.json` 的 `marks.<封面>.<id>` 写名称 / 示例 / 说明 (两种语言),
 * 再由卡片把内容交给 `components/cover-marks/cover-marks.tsx`. 位置、样子与用户的设置都不用管.
 * 同一位置里默认按登记的先后排. id 存进用户设置 (`ui.cover_marks`), 定了就不要改名.
 */
import {
  IconAlertTriangle,
  IconArchive,
  IconBadgeHd,
  IconBan,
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
  IconPlayerPause,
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
  defaults: MarkStyle;
}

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
  { filled, ...style }: Partial<MarkStyle> & { filled?: boolean } = {},
) {
  return {
    id,
    icon,
    filled,
    shape: "chip" as const,
    defaults: { ...CHIP, position, icon_color: iconColor, ...style },
  };
}

function badge<const Id extends string>(
  id: Id,
  color: ColorToken,
  { icon, ...style }: Partial<MarkStyle> & { icon?: TablerIcon } = {},
) {
  return {
    id,
    icon,
    shape: "badge" as const,
    defaults: { ...CHIP, size: 10, background: color, opacity: 100, ...style },
  };
}

/** 实底上的字与图标按底色取黑或白. */
const AUTO = { text_color: "auto", icon_color: "auto" } as const;

export const COVER_MARKS = {
  movie: [
    chip("censored", "top_left", IconBlur, "gray.4"),
    chip("uncensored", "top_left", IconEye, "red.4"),
    chip("cracked", "top_left", IconLockOpen, "grape.3"),
    chip("leaked", "top_left", IconDroplet, "teal.3"),
    chip("performer_flag", "top_left_2", IconAlertTriangle, "yellow.4"),
    chip("compilation", "top_left_2", IconStack2, "violet.3"),
    chip("held", "top_right", IconPlayerPause, "yellow.4"),
    chip("missing", "top_right", IconAlertTriangle, "yellow.4"),
    chip("source_none", "top_right", IconMinus, "gray.4"),
    chip("discarded", "top_right", IconArchive, "orange.4"),
    chip("vr", "top_right", IconView360, "violet.3"),
    chip("score", "top_right", IconStar, "yellow.4", { filled: true }),
    chip("my_score", "top_right", IconUserStar, "grape.3"),
    chip("subtitle", "bottom_left_2", IconSubtitles, "yellow.4"),
    chip("age", "bottom_left_2", IconUser, "grape.3"),
    chip("definition", "bottom_left", IconBadgeHd, "blue.4", { font: "mono" }),
    chip("release", "bottom_right", IconCalendar, "cyan.3", { font: "mono" }),
  ],
  actor: [
    chip("female", "top_left", IconGenderFemale, "pink.3", { content: "icon" }),
    chip("male", "top_left", IconGenderMale, "blue.3", { content: "icon" }),
    chip("films", "top_right", IconMovie, "grape.3"),
    chip("overview_failed", "bottom_left", IconLanguageOff, "red.4"),
    chip("age", "bottom_right", IconCalendar, "cyan.3", { font: "mono" }),
  ],
  work: [
    badge("discarded", "red.filled"),
    badge("owned", "teal.filled"),
    badge("metadata_only", "blue.filled"),
    badge("missing", "red.filled"),
    badge("held", "yellow.filled"),
    badge("edition", "grape.filled"),
    badge("download_pending", "blue.filled", { ...AUTO, icon: IconClock }),
    badge("download_links", "teal.filled", { ...AUTO, icon: IconLink }),
    badge("download_not_found", "yellow.filled", { ...AUTO, icon: IconSearchOff }),
    badge("download_discarded", "red.filled", { ...AUTO, icon: IconBan }),
    badge("download_again", "blue.filled", { ...AUTO, icon: IconRefresh }),
    badge("new", "yellow.filled", AUTO),
    badge("mgstage", "gray.filled"),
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
