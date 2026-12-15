// (fork) 设置里可隐藏的上游功能: 读 `ui.hidden_features`, 决定导航项与页面内入口是否显示.
// 只隐藏入口, 页面与后端接口不变; 配置还没取到时一律显示, 避免加载瞬间闪掉导航.
import { useMemo } from "react";
import type { UiFeature } from "@/client/types.gen";
import { useConfig } from "@/hooks/use-config";

export type FeatureKey = UiFeature;

/** 设置页展示顺序. */
export const FEATURE_KEYS: readonly FeatureKey[] = [
  "agent",
  "feeds",
  "saved_queries",
  "manual",
  "comments",
  "playback",
];

/** 导航路径 (及其子路径) 属于哪个可隐藏功能; 不在表里的路径永远显示 (插件页不能隐藏). */
const PATH_FEATURES: ReadonlyArray<readonly [string, FeatureKey]> = [
  ["/feeds", "feeds"],
  ["/saved-queries", "saved_queries"],
  ["/manual", "manual"],
];

/** 页面路径对应的可隐藏功能; 首页 `/` 是助理对话. */
export function featureOfPath(pathname: string): FeatureKey | null {
  if (pathname === "/") return "agent";
  for (const [prefix, feature] of PATH_FEATURES) {
    if (pathname === prefix || pathname.startsWith(`${prefix}/`)) return feature;
  }
  return null;
}

export function useHiddenFeatures(): ReadonlySet<FeatureKey> {
  const { data } = useConfig();
  const list = data?.ui?.hidden_features;
  return useMemo(() => new Set<FeatureKey>(list ?? []), [list]);
}

export function useFeatureVisible(key: FeatureKey): boolean {
  return !useHiddenFeatures().has(key);
}

export function isPathVisible(hidden: ReadonlySet<FeatureKey>, pathname: string): boolean {
  const feature = featureOfPath(pathname);
  return feature == null || !hidden.has(feature);
}
