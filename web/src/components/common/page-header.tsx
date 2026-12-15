import { Breadcrumbs, Group, Stack, Text, Title } from "@mantine/core";
import type { ReactNode } from "react";

export interface PageHeaderProps {
  /** 详情页的上级路径, 由调用方给出 Anchor / 文本; 列表页不传. */
  breadcrumbs?: ReactNode[];
  title: ReactNode;
  /** 紧跟标题的计数, 写「共 N 条」. */
  count?: ReactNode;
  /** 一行说明. */
  description?: ReactNode;
  /** 主动作至多一个 (filled sm + 16px 左图标), 其余 default sm. */
  actions?: ReactNode;
}

/**
 * 页面标题区 (fork): 面包屑 / 标题 + 计数 / 说明 在左, 动作在右.
 * 窄屏动作整体换到标题下一行, 不挤压标题.
 */
export function PageHeader({ breadcrumbs, title, count, description, actions }: PageHeaderProps) {
  return (
    <Stack gap={4}>
      {breadcrumbs && breadcrumbs.length > 0 && (
        <Breadcrumbs separatorMargin="xs">{breadcrumbs}</Breadcrumbs>
      )}
      <Group justify="space-between" align="flex-start" gap="sm" wrap="wrap">
        <Stack gap={2} miw={0} style={{ flex: "1 1 16rem" }}>
          <Group gap="sm" align="baseline" wrap="wrap">
            <Title order={2}>{title}</Title>
            {count != null && (
              <Text size="sm" c="dimmed">
                {count}
              </Text>
            )}
          </Group>
          {description && (
            <Text size="sm" c="dimmed" component="div">
              {description}
            </Text>
          )}
        </Stack>
        {actions && (
          <Group gap="xs" wrap="wrap" style={{ flexShrink: 0, maxWidth: "100%" }}>
            {actions}
          </Group>
        )}
      </Group>
    </Stack>
  );
}
