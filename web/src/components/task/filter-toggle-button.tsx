import { Button } from "@mantine/core";
import type { ReactNode } from "react";

/** 任务页的开关式筛选按钮 (docs/dev/ui-guidelines.md §4: 关 default / 开 filled); 列表视图与分组视图共用. */
export function FilterToggleButton({
  active,
  icon,
  onToggle,
  children,
}: {
  active: boolean;
  icon: ReactNode;
  onToggle: () => void;
  children: ReactNode;
}) {
  return (
    <Button
      size="xs"
      variant={active ? "filled" : "default"}
      leftSection={icon}
      aria-pressed={active}
      onClick={onToggle}
    >
      {children}
    </Button>
  );
}
