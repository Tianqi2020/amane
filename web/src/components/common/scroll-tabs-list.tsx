import { Tabs, type TabsListProps } from "@mantine/core";
import classes from "./scroll-tabs-list.module.css";

/**
 * Tabs.List (fork): 超宽时横向滚动, 不折行也不被相邻控件盖住 (窄屏 / 标签多的页面用).
 * 标签本身不收缩, 文字不换行.
 */
export function ScrollTabsList({ className, ...props }: TabsListProps) {
  return (
    <Tabs.List {...props} className={className ? `${classes.list} ${className}` : classes.list} />
  );
}
