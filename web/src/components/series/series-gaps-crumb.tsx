import { Anchor } from "@mantine/core";
import { Link, useRouter } from "@tanstack/react-router";
import type { MouseEvent } from "react";
import { useTranslation } from "react-i18next";
import { isSafeOrigin } from "@/lib/origin";

/**
 * 系列详情页面包屑第一节「系列补全」: 带来处 (`from`, 列表当时的地址含搜索 / 种类 / 页码) 时原样回去,
 * 没有时回到原来的标签页.
 */
export function SeriesGapsCrumb({
  from,
  tab,
}: {
  from: string | undefined;
  tab: "overview" | "subscriptions" | "new" | undefined;
}) {
  const { t } = useTranslation("common");
  const router = useRouter();
  const label = t("nav.seriesGaps");
  if (from === undefined || !isSafeOrigin(from) || !from.startsWith("/series-gaps")) {
    return (
      <Link to="/series-gaps" search={{ tab }} style={{ textDecoration: "none" }}>
        <Anchor component="span" size="sm">
          {label}
        </Anchor>
      </Link>
    );
  }
  return (
    <Anchor
      href={from}
      size="sm"
      onClick={(event: MouseEvent<HTMLAnchorElement>) => {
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
        router.history.push(from);
      }}
    >
      {label}
    </Anchor>
  );
}
