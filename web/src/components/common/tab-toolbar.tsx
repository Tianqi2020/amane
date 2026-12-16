import { Group } from "@mantine/core";
import type { ReactNode } from "react";

/**
 * 分页内容区顶部的工具栏行 (fork): 左侧计数 / 说明 / 筛选开关, 右侧是这个分页自己的操作 (新建、刷新、清空…).
 * 带分页的页面里, 页头 (标题 + 页面级操作) 与分页切换由外层统一渲染, 分页内容组件不得自己渲染
 * `PageHeader` 或标题 (ui-lint 规则 nested-page-header); 分页特有的计数与按钮一律放这一行.
 * 最小高度 36 (与 size=36 的图标按钮一致), 各分页之间这一行的高度不抖动.
 */
export function TabToolbar({ start, end }: { start?: ReactNode; end?: ReactNode }) {
  return (
    <Group
      justify="space-between"
      align="center"
      wrap="wrap"
      gap="sm"
      mih={36}
      style={{ flexShrink: 0 }}
    >
      <Group gap="sm" align="center" wrap="nowrap" style={{ minWidth: 0, flex: "1 1 auto" }}>
        {start}
      </Group>
      {end != null && (
        <Group gap="xs" align="center" wrap="wrap" ml="auto" style={{ maxWidth: "100%" }}>
          {end}
        </Group>
      )}
    </Group>
  );
}
