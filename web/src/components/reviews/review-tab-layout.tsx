import { Group, Skeleton, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { EmptyState } from "@/components/common/empty-state";
import { ListPagination } from "@/components/common/list-pagination";
import { QueryError } from "@/components/common/query-error";
import { type PageChange } from "@/hooks/use-page-in-range";

export interface ReviewTabLayoutProps {
  /** 说明段 (一两句, sm dimmed). */
  description?: ReactNode;
  /** 说明下方的汇总 (徽标行等). */
  summary?: ReactNode;
  /** 子切换 (用 `EnumToggle`, 统一 sm). */
  toggle?: ReactNode;
  /** 工具行左侧的总数, 显示「共 N 条」; 数据没到时传 undefined. */
  count?: number;
  /** 工具行右侧的动作 (按钮统一 sm). */
  toolbar?: ReactNode;
  /** 紧跟工具行下方的整行内容 (批量条、放行说明输入框等). */
  belowToolbar?: ReactNode;
  /** 列表查询还没有任何数据: 显示占位, 不显示空状态. */
  loading?: boolean;
  /** 列表查询的错误; 显示提示与重试, 手头有旧数据时照常列出. */
  error?: unknown;
  onRetry?: () => void;
  errorTitle?: string;
  /** 列表为空时显示 `EmptyState`. */
  empty?: boolean;
  emptyMessage?: ReactNode;
  /** 空状态下方的额外内容 (补充说明、去别处的链接). */
  emptyAction?: ReactNode;
  page?: number;
  totalPages?: number;
  onPageChange?: PageChange;
  children: ReactNode;
}

/**
 * 待处理页各标签页的统一骨架 (fork): 说明段 / 汇总 / 子切换 + 工具行 / 列表区 (加载、出错、空状态) / 分页.
 * 只管外壳, 数据与操作逻辑留在各标签页自己.
 */
export function ReviewTabLayout({
  description,
  summary,
  toggle,
  count,
  toolbar,
  belowToolbar,
  loading = false,
  error,
  onRetry,
  errorTitle,
  empty = false,
  emptyMessage,
  emptyAction,
  page = 1,
  totalPages = 1,
  onPageChange,
  children,
}: ReviewTabLayoutProps) {
  const { t } = useTranslation("nfoReviews");
  const failed = error != null;
  // 出错且手头没有数据: 只给错误提示, 不能再写「没有待审」.
  const blank = loading || (failed && empty);
  return (
    <Stack gap="md">
      {description != null && (
        <Text size="sm" c="dimmed">
          {description}
        </Text>
      )}
      {summary}
      {(toggle != null || count != null || toolbar != null) && (
        <Group justify="space-between" align="center" gap="sm" wrap="wrap" mih={36}>
          {(toggle != null || count != null) && (
            <Group gap="sm" wrap="wrap">
              {toggle}
              {count != null && (
                <Text size="sm" c="dimmed">
                  {t("totalCount", { num: count })}
                </Text>
              )}
            </Group>
          )}
          {toolbar != null && (
            <Group gap="xs" wrap="wrap" justify="flex-end" ml="auto">
              {toolbar}
            </Group>
          )}
        </Group>
      )}
      {belowToolbar}
      {failed && <QueryError error={error} onRetry={() => onRetry?.()} title={errorTitle} />}
      {loading ? (
        <Stack gap="xs" data-testid="review-loading">
          <Skeleton h={40} />
          <Skeleton h={40} />
          <Skeleton h={40} />
        </Stack>
      ) : blank ? null : empty ? (
        <EmptyState message={emptyMessage} action={emptyAction} />
      ) : (
        children
      )}
      {onPageChange != null && !blank && (
        <ListPagination totalPages={totalPages} page={page} onChange={onPageChange} />
      )}
    </Stack>
  );
}
