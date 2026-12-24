// (fork) 一枚封面标记. 样子来自登记表与用户设置, 见 lib/cover-marks.
import { Tooltip } from "@mantine/core";
import type { HTMLAttributes, ReactNode } from "react";
import type { ResolvedMark } from "@/lib/cover-marks/resolve";
import classes from "./cover-marks.module.css";

/** 卡片交给标记的内容. */
export interface MarkContent {
  label: ReactNode;
  /** 悬浮说明; 只显示图标的标记没给时用文字. */
  title?: ReactNode;
  /** 文字后面的附加图标, 如「原片都在库」的勾. */
  trailing?: ReactNode;
  onClick?: () => void;
  testId?: string;
}

interface CoverMarkChipProps extends Omit<HTMLAttributes<HTMLSpanElement>, "content" | "title"> {
  mark: ResolvedMark;
  content: MarkContent;
  /** 设置页的预览: 不出悬浮说明, 也不响应卡片给的点击. */
  inert?: boolean;
}

export function CoverMarkChip({
  mark,
  content,
  inert = false,
  className,
  style,
  ...rest
}: CoverMarkChipProps) {
  const { icon: Icon, filled } = mark.def;
  const iconOnly = mark.style.content === "icon";
  const title = inert ? undefined : (content.title ?? (iconOnly ? content.label : undefined));
  const onClick = inert ? undefined : content.onClick;
  const chip = (
    <span
      className={[
        classes.mark,
        title != null || onClick !== undefined ? classes.active : "",
        className ?? "",
      ].join(" ")}
      style={{ ...mark.chip, cursor: onClick ? "pointer" : undefined, ...style }}
      data-cover-mark={mark.key}
      data-testid={content.testId}
      role={iconOnly ? "img" : undefined}
      aria-label={iconOnly && typeof content.label === "string" ? content.label : undefined}
      onClick={onClick}
      {...rest}
    >
      {Icon && mark.style.content !== "text" && (
        <Icon
          className={classes.icon}
          style={mark.icon}
          fill={filled ? "currentColor" : "none"}
          aria-hidden
        />
      )}
      {!iconOnly && <span className={classes.label}>{content.label}</span>}
      {content.trailing}
    </span>
  );
  return title == null ? chip : <Tooltip label={title}>{chip}</Tooltip>;
}
