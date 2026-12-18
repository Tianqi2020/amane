// (fork) 详情页面包屑第一节: 带来处 (`from`) 时指回来处, 否则保持原来的固定入口.
import { Anchor } from "@mantine/core";
import { Link, useRouter } from "@tanstack/react-router";
import type { MouseEvent } from "react";
import { useResolvedOrigin } from "@/lib/origin";

interface OriginCrumbProps {
  /** 详情页收到的 `from` (已由路由 schema 校验过一次, 这里再校验). */
  from: string | undefined;
  /** 没有来处时的固定入口. */
  fallbackTo: "/meta" | "/actors" | "/catalog" | "/libraries";
  fallbackLabel: string;
}

export function OriginCrumb({ from, fallbackTo, fallbackLabel }: OriginCrumbProps) {
  const origin = useResolvedOrigin(from);
  const router = useRouter();
  if (origin == null) {
    return (
      <Anchor component={Link} to={fallbackTo} size="sm">
        {fallbackLabel}
      </Anchor>
    );
  }
  return (
    <Anchor
      href={origin.href}
      size="sm"
      onClick={(event: MouseEvent<HTMLAnchorElement>) => {
        // 保留中键 / 修饰键的浏览器行为, 其余走站内导航 (不整页刷新).
        if (
          event.button !== 0 ||
          event.metaKey ||
          event.ctrlKey ||
          event.shiftKey ||
          event.altKey
        ) {
          return;
        }
        event.preventDefault();
        router.history.push(origin.href);
      }}
    >
      {origin.label}
    </Anchor>
  );
}
