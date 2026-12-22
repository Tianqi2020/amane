import { Group, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { EmptyState } from "@/components/common/empty-state";
import { ListPagination } from "@/components/common/list-pagination";
import { type PageChange } from "@/hooks/use-page-in-range";

export interface ReviewTabLayoutProps {
  /** 说明段 (一两句, sm dimmed). */
  description?: ReactNode;
  /** 说明下方的汇总 (徽标行等). */
  summary?: ReactNode;
  /** 子切换 (用 `EnumToggle`, 统一 sm). */
  toggle?: ReactNode;
  /** 子切换同一行右侧的动作 / 计数. */
  toolbar?: ReactNode;
  /** 紧跟工具行下方的整行内容 (批量重试条、放行说明输入框等). */
  belowToolbar?: ReactNode;
  /** 列表为空且不在加载中时显示 `EmptyState`. */
  empty?: boolean;
  emptyMessage?: ReactNode;
  page?: number;
  totalPages?: number;
  onPageChange?: PageChange;
  children: ReactNode;
}

/**
 * 待处理页各标签页的统一骨架 (fork): 说明段 / 汇总 / 子切换 + 工具行 / 列表区 (空状态) / 分页.
 * 只管外壳, 数据与操作逻辑留在各标签页自己.
 */
export function ReviewTabLayout({
  description,
  summary,
  toggle,
  toolbar,
  belowToolbar,
  empty = false,
  emptyMessage,
  page = 1,
  totalPages = 1,
  onPageChange,
  children,
}: ReviewTabLayoutProps) {
  return (
    <Stack gap="md">
      {description != null && (
        <Text size="sm" c="dimmed">
          {description}
        </Text>
      )}
      {summary}
      {(toggle != null || toolbar != null) && (
        <Group justify="space-between" align="center" gap="sm" wrap="wrap">
          {toggle}
          {toolbar}
        </Group>
      )}
      {belowToolbar}
      {empty ? <EmptyState message={emptyMessage} /> : children}
      {onPageChange != null && (
        <ListPagination totalPages={totalPages} page={page} onChange={onPageChange} />
      )}
    </Stack>
  );
}
