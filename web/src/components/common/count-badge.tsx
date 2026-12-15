import { Badge, type BadgeProps } from "@mantine/core";

export interface CountBadgeProps extends Omit<BadgeProps, "children" | "circle" | "size"> {
  count: number;
  /** 超过该值显示为「N+」, 默认 99. */
  max?: number;
}

/**
 * 计数徽标 (fork): sm, 宽度随内容, 超限显示 99+. 不用 `circle` (两位数以上会被截断).
 */
export function CountBadge({ count, max = 99, variant = "light", ...props }: CountBadgeProps) {
  return (
    <Badge size="sm" variant={variant} {...props}>
      {count > max ? `${max}+` : count}
    </Badge>
  );
}
