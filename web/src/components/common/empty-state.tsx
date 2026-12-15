import { Button, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

export interface EmptyStateProps {
  /** `empty`: 本来就没有数据; `filtered`: 有数据但筛选后没有结果 (此时给 `onClearFilters`). */
  variant?: "empty" | "filtered";
  icon?: ReactNode;
  /** 覆盖默认说明. */
  message?: ReactNode;
  /** 清空筛选; 仅 `filtered` 显示按钮. */
  onClearFilters?: () => void;
  /** 额外动作 (例如「新建」). */
  action?: ReactNode;
}

/** 空状态 (fork): 居中, 可选图标 + 一行 sm dimmed 说明 + 可选按钮. */
export function EmptyState({
  variant = "empty",
  icon,
  message,
  onClearFilters,
  action,
}: EmptyStateProps) {
  const { t } = useTranslation("common");
  return (
    <Stack align="center" gap="xs" py="xl">
      {icon}
      <Text size="sm" c="dimmed" ta="center">
        {message ?? (variant === "filtered" ? t("emptyState.filtered") : t("status.empty"))}
      </Text>
      {variant === "filtered" && onClearFilters && (
        <Button size="xs" variant="default" onClick={onClearFilters}>
          {t("emptyState.clearFilters")}
        </Button>
      )}
      {action}
    </Stack>
  );
}
