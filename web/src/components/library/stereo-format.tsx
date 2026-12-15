import { Badge, Menu, Tooltip } from "@mantine/core";
import { IconCube3dSphere } from "@tabler/icons-react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { MediaFileResponse, StereoFormat } from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { STEREO_FORMATS } from "@/lib/exhaustive-maps";

/** 菜单里「自动」对应 `null`: 清除手动值, 恢复按宽高比自动推断. */
export type StereoChoice = StereoFormat | null;

function choiceKey(choice: StereoChoice): StereoFormat | "auto" {
  return choice ?? "auto";
}

/** 3D 格式选项, 单行菜单与批量菜单共用; `current` 只在单行时给出, 用于标出当前手动值. */
export function StereoMenuItems({
  onPick,
  disabled,
  current,
}: {
  onPick: (choice: StereoChoice) => void;
  disabled?: boolean;
  current?: StereoChoice;
}) {
  const { t } = useTranslation("library");
  const choices: StereoChoice[] = [null, ...STEREO_FORMATS];
  return (
    <>
      {choices.map((choice) => (
        <Menu.Item
          key={choiceKey(choice)}
          disabled={disabled}
          fw={current !== undefined && current === choice ? 700 : undefined}
          onClick={() => onPick(choice)}
        >
          {t(`stereo.options.${choiceKey(choice)}`)}
        </Menu.Item>
      ))}
    </>
  );
}

/**
 * 行内 3D 格式控件: 有有效值时是徽章 (手动值实心, 自动推断值描边), 没有值时是一个弱化的图标;
 * 两者点开都是同一份选项菜单.
 */
export function StereoCell({
  item,
  onPick,
  disabled,
}: {
  item: Pick<MediaFileResponse, "stereo_format" | "stereo_format_manual">;
  onPick: (choice: StereoChoice) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation("library");
  const value = item.stereo_format ?? null;
  const manual = item.stereo_format_manual === true;
  const target: ReactNode =
    value == null ? (
      <HintedActionIcon
        variant="subtle"
        color="gray"
        size="xs"
        label={t("stereo.set")}
        disabled={disabled}
      >
        <IconCube3dSphere size={14} />
      </HintedActionIcon>
    ) : (
      <Tooltip label={manual ? t("stereo.manualHint") : t("stereo.autoHint")}>
        <Badge
          size="sm"
          variant={manual ? "filled" : "outline"}
          color="grape"
          style={{ cursor: "pointer" }}
        >
          {t(`stereo.options.${value}`)}
        </Badge>
      </Tooltip>
    );
  return (
    <Menu position="bottom-start" withinPortal>
      <Menu.Target>{target}</Menu.Target>
      <Menu.Dropdown>
        <Menu.Label>{t("stereo.set")}</Menu.Label>
        <StereoMenuItems disabled={disabled} onPick={onPick} current={manual ? value : null} />
      </Menu.Dropdown>
    </Menu>
  );
}

/** 实测规格, 如 `3840×2160 · 60fps`; 宽高与帧率都读不出时返回 null. */
export function formatVideoSpec(
  item: Pick<MediaFileResponse, "video_width" | "video_height" | "video_frame_rate">,
): string | null {
  const parts: string[] = [];
  if (item.video_width != null && item.video_height != null) {
    parts.push(`${item.video_width}×${item.video_height}`);
  }
  if (item.video_frame_rate != null) {
    parts.push(`${Number(item.video_frame_rate.toFixed(2))}fps`);
  }
  return parts.length > 0 ? parts.join(" · ") : null;
}
