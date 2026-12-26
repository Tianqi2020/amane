import { Tabs, type TabsListProps } from "@mantine/core";
import { useEffect, useRef } from "react";
import classes from "./scroll-tabs-list.module.css";

/** 只动列表自己的横向滚动, 不用 scrollIntoView (它会带着整页竖向滚动). */
function reveal(list: HTMLElement, tab: HTMLElement) {
  const box = list.getBoundingClientRect();
  const rect = tab.getBoundingClientRect();
  // 比列表还宽的页签以左端为准.
  if (rect.left < box.left || rect.width > box.width) list.scrollLeft += rect.left - box.left;
  else if (rect.right > box.right) list.scrollLeft += rect.right - box.right;
}

/**
 * 选中的页签 (含首次打开) 滚到可见处. 选中项没变时, 只在用户还没碰过列表前跟着内容变化
 * (计数徽标晚到会把选中页签挤出去); 用户滑动之后不再拉回.
 */
function useRevealSelected() {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const list = ref.current;
    if (list == null) return;
    // 记元素本身: Mantine 的页签 id 挂载后会换一次, 按 id 比会把同一项当成换了选中项.
    let selected: HTMLElement | null = null;
    let touched = false;
    const check = () => {
      const tab = list.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]');
      if (tab == null) return;
      if (tab !== selected) {
        selected = tab;
        touched = false;
      } else if (touched) return;
      reveal(list, tab);
    };
    const touch = () => {
      touched = true;
    };
    const events = ["pointerdown", "touchstart", "wheel", "keydown"] as const;
    for (const name of events) list.addEventListener(name, touch, { passive: true });
    const observer = new MutationObserver(check);
    observer.observe(list, {
      subtree: true,
      childList: true,
      attributeFilter: ["aria-selected"],
    });
    check();
    return () => {
      observer.disconnect();
      for (const name of events) list.removeEventListener(name, touch);
    };
  }, []);
  return ref;
}

/**
 * Tabs.List (fork): 超宽时横向滚动, 不折行也不被相邻控件盖住 (窄屏 / 标签多的页面用).
 * 标签本身不收缩, 文字不换行; 选中的页签自动滚到可见处.
 */
export function ScrollTabsList({ className, ...props }: TabsListProps) {
  const ref = useRevealSelected();
  return (
    <Tabs.List
      {...props}
      ref={ref}
      className={className ? `${classes.list} ${className}` : classes.list}
    />
  );
}
