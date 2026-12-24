import { Badge, Box, Group } from "@mantine/core";
import {
  IconBadgeHd,
  IconBlur,
  IconDroplet,
  IconEye,
  IconLockOpen,
  IconSubtitles,
} from "@tabler/icons-react";
import type { TFunction } from "i18next";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { FilePhaseSummary, Mosaic } from "@/client/types.gen";
import { OverlayChip, OverlayChipLabel } from "@/components/media/overlay-chip";
import { exhaustiveRecord } from "@/lib/exhaustive";

export type FilePhaseLike = {
  has_subtitle?: boolean;
  /** 条目相位才有: 有码 / 无码由条目类型决定, 与挂载文件无关. */
  censored?: boolean;
  uncensored?: boolean;
  mosaics?: Array<Mosaic>;
  /** 文件相位: 这一份文件自己的马赛克标记. */
  mosaic?: Mosaic | null;
  definition?: string | null;
};

export type PhaseChipKey = "sub" | "cen" | "u" | "crack" | "leak" | "def";

type PhaseChip = { key: PhaseChipKey; label: string };

const PHASE_CHIP = exhaustiveRecord<PhaseChipKey>()({
  sub: {
    color: "yellow",
    Icon: IconSubtitles,
    iconColor: "var(--mantine-color-yellow-4)",
  },
  cen: {
    color: "gray",
    Icon: IconBlur,
    iconColor: "var(--mantine-color-gray-4)",
  },
  u: {
    color: "red",
    Icon: IconEye,
    iconColor: "var(--mantine-color-red-4)",
  },
  crack: {
    color: "grape",
    Icon: IconLockOpen,
    iconColor: "var(--mantine-color-grape-3)",
  },
  leak: {
    color: "teal",
    Icon: IconDroplet,
    iconColor: "var(--mantine-color-teal-3)",
  },
  def: {
    color: "blue",
    Icon: IconBadgeHd,
    iconColor: "var(--mantine-color-blue-4)",
  },
});

/** 有码按性质给: 带无码标记的副本算无码, 不亮有码; 条目 overlay 与文件行共用. */
function showsCensored(phase: FilePhaseLike): boolean {
  return phase.censored === true;
}

/** 无码: 条目给了布尔值就用它 (类型已并上文件标记), 否则退回看这一份文件自己的标记. */
function showsUncensored(phase: FilePhaseLike): boolean {
  if (phase.uncensored != null) return phase.uncensored;
  return phase.mosaic === "uncensored";
}

function hasMosaic(phase: FilePhaseLike, mosaic: Mosaic): boolean {
  if (phase.mosaics?.includes(mosaic)) return true;
  return phase.mosaic === mosaic;
}

export function mosaicChips(phase: FilePhaseLike, t: TFunction<"metadata">): PhaseChip[] {
  const chips: PhaseChip[] = [];
  if (showsCensored(phase)) {
    chips.push({ key: "cen", label: t("filePhase.censored") });
  }
  if (showsUncensored(phase)) {
    chips.push({ key: "u", label: t("filePhase.uncensored") });
  }
  if (hasMosaic(phase, "cracked")) {
    chips.push({ key: "crack", label: t("filePhase.cracked") });
  }
  if (hasMosaic(phase, "leaked")) {
    chips.push({ key: "leak", label: t("filePhase.leaked") });
  }
  return chips;
}

export function mediaChips(phase: FilePhaseLike, t: TFunction<"metadata">): PhaseChip[] {
  const chips: PhaseChip[] = [];
  if (phase.has_subtitle) {
    chips.push({ key: "sub", label: t("filePhase.subtitle") });
  }
  if (phase.definition) {
    chips.push({ key: "def", label: phase.definition });
  }
  return chips;
}

function PhaseOverlayChip({ chip }: { chip: PhaseChip }) {
  const meta = PHASE_CHIP[chip.key];
  const monospace = chip.key === "def";
  return (
    <OverlayChip>
      <meta.Icon size={12} color={meta.iconColor} />
      <OverlayChipLabel ff={monospace ? "monospace" : undefined} lts={monospace ? 0.3 : undefined}>
        {chip.label}
      </OverlayChipLabel>
    </OverlayChip>
  );
}

interface FilePhaseBadgesProps {
  phase: FilePhaseLike | FilePhaseSummary | null | undefined;
  size?: "xs" | "sm";
  variant?: "filled" | "light";
}

/** 条目相位与文件行共用: 有码 / 无码取条目相位, 破解 / 流出 / 中字 / 分辨率取文件行. */
export function FilePhaseBadges({ phase, size = "xs", variant = "filled" }: FilePhaseBadgesProps) {
  const { t } = useTranslation("metadata");
  if (phase == null) return null;

  const media = mediaChips(phase, t);
  const badges = [
    ...media.filter((chip) => chip.key === "sub"),
    ...mosaicChips(phase, t),
    ...media.filter((chip) => chip.key === "def"),
  ];
  if (badges.length === 0) return null;

  const iconSize = size === "sm" ? 12 : 10;
  return (
    <Group gap={4} wrap="wrap">
      {badges.map((badge) => {
        const meta = PHASE_CHIP[badge.key];
        return (
          <Badge
            key={badge.key}
            size={size}
            color={meta.color}
            variant={variant}
            c={variant === "light" ? "var(--mantine-color-text)" : undefined}
            leftSection={<meta.Icon size={iconSize} />}
          >
            {badge.label}
          </Badge>
        );
      })}
    </Group>
  );
}

// 上下各一条横带, 两端各占一个角. 右角按内容宽度钉在角上, 左角占掉剩余宽度并在
// 自己内部折行; 两者在同一个 flex 流里, 因此不会互相重叠.
const CORNER_BAND = {
  position: "absolute",
  left: 6,
  right: 6,
  display: "flex",
  // 两个角实在并排放不下时整条横带折行, 绝不交叠.
  flexWrap: "wrap",
  gap: 6,
  zIndex: 1,
} as const;

const CORNER_TOP_BAND = { ...CORNER_BAND, top: 6, alignItems: "flex-start" } as const;
// 底部固定两行 (column-reverse, 第一个子元素在最底): 最底一行左分辨率、右日期, 都不换行, 窄时日期省略;
// 其上一行放中字、年龄等其它属性, 有内容才出现, 自己内部折行向上长. 角标多少、卡片宽窄都不改变各自所在行.
const CORNER_BOTTOM_BAND = {
  position: "absolute",
  left: 6,
  right: 6,
  bottom: 6,
  display: "flex",
  flexDirection: "column-reverse",
  gap: 4,
  zIndex: 1,
} as const;
const CORNER_BOTTOM_LAST_ROW = {
  display: "flex",
  flexWrap: "nowrap",
  alignItems: "flex-end",
  justifyContent: "space-between",
  gap: 4,
} as const;
const CORNER_BOTTOM_LAST_LEFT = { flex: "0 0 auto" } as const;
const CORNER_BOTTOM_LAST_RIGHT = {
  display: "flex",
  flex: "0 1 auto",
  minWidth: 0,
  marginLeft: "auto",
  justifyContent: "flex-end",
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
} as const;
const CORNER_BOTTOM_ATTR_ROW = { display: "flex", flexWrap: "wrap", gap: 4 } as const;

const CORNER_LEFT = {
  display: "flex",
  flexWrap: "wrap",
  gap: 4,
  flex: "1 1 auto",
  // 至少容得下最宽的一枚; 再挤就让整条横带折行, 而不是压到右角身上.
  minWidth: "min-content",
} as const;
/** 左上角两行: 第一行马赛克组 (有码…), 第二行追加项 (变性 / 伪娘标记), 评分等固定在右上角, 不受它影响. */
const CORNER_LEFT_COLUMN = {
  display: "flex",
  flexDirection: "column",
  alignItems: "flex-start",
  gap: 4,
  flex: "1 1 0",
  minWidth: 0,
  overflow: "hidden",
} as const;
const CORNER_RIGHT = {
  display: "flex",
  gap: 4,
  flex: "0 0 auto",
  marginLeft: "auto",
  justifyContent: "flex-end",
} as const;

interface FilePhaseOverlayProps {
  phase: FilePhaseLike | FilePhaseSummary | null | undefined;
  /** 左下角追加 (出演年龄), 与中字/分辨率同组. */
  bottomExtra?: ReactNode;
  /** 左上角追加 (变性 / 伪娘标记), 放在马赛克组 (有码) 的下一行, 不挤右上角的评分. */
  topLeftExtra?: ReactNode;
  /** 右上角追加 (VR / 评分), 与马赛克组同角. */
  topRight?: ReactNode;
  /** 右下角追加 (发行日期), 与中字/分辨率同角. */
  bottomRight?: ReactNode;
  /** (fork) 左上角让出的高度: 选择模式的勾选框在那里, 马赛克组排到它下一行 (同一行在窄卡片上会被评分挤断). */
  topLeftInset?: number;
}

/**
 * 海报/封面 CSS 水印. 左上马赛克组, 左下中字+分辨率; 样式对齐右角 chip.
 *
 * (fork) 本 fork 的封面改由 `components/cover-marks/` 按用户设置显示, 不再用它; 上游在这里加角标时, 到
 * `lib/cover-marks/registry.ts` 登记一条.
 */
export function FilePhaseOverlay({
  phase,
  bottomExtra,
  topLeftExtra,
  topRight,
  bottomRight,
  topLeftInset = 0,
}: FilePhaseOverlayProps) {
  const { t } = useTranslation("metadata");
  const mosaic = phase != null ? mosaicChips(phase, t) : [];
  const media = phase != null ? mediaChips(phase, t) : [];
  const subtitleChip = media.find((chip) => chip.key === "sub");
  const definitionChip = media.find((chip) => chip.key === "def");

  return (
    <>
      {(mosaic.length > 0 || topLeftExtra != null || topRight != null) && (
        <Box style={CORNER_TOP_BAND}>
          <Box style={{ ...CORNER_LEFT_COLUMN, paddingBlockStart: topLeftInset }}>
            <Box style={CORNER_LEFT}>
              {mosaic.map((chip) => (
                <PhaseOverlayChip key={chip.key} chip={chip} />
              ))}
            </Box>
            {topLeftExtra}
          </Box>
          <Box style={CORNER_RIGHT}>{topRight}</Box>
        </Box>
      )}
      {(media.length > 0 || bottomExtra != null || bottomRight != null) && (
        <Box style={CORNER_BOTTOM_BAND}>
          {(definitionChip != null || bottomRight != null) && (
            <Box style={CORNER_BOTTOM_LAST_ROW}>
              <Box style={CORNER_BOTTOM_LAST_LEFT}>
                {definitionChip != null && <PhaseOverlayChip chip={definitionChip} />}
              </Box>
              {bottomRight != null && <Box style={CORNER_BOTTOM_LAST_RIGHT}>{bottomRight}</Box>}
            </Box>
          )}
          {(subtitleChip != null || bottomExtra != null) && (
            <Box style={CORNER_BOTTOM_ATTR_ROW}>
              {subtitleChip != null && <PhaseOverlayChip chip={subtitleChip} />}
              {bottomExtra}
            </Box>
          )}
        </Box>
      )}
    </>
  );
}
