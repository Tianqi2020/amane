// (fork) 日志页等级按钮的取值: 选的是「显示哪些等级」, 没选的等级不显示; 默认信息及以上.
// 与 `lib/log-filter.ts` 分开: 界面偏好 store 读取这里的默认值, 分开后 liqe 不随 store 进入主包.
import { LOG_LEVELS, type LogLevel } from "@/lib/exhaustive-maps";

/** 默认显示的等级: 信息及以上, 调试默认不显示. */
export const DEFAULT_SHOWN_LOG_LEVELS: readonly LogLevel[] = [
  "INFO",
  "WARNING",
  "ERROR",
  "CRITICAL",
];

/**
 * 本机存下的等级选择逐项校验, 按 `LOG_LEVELS` 的顺序返回.
 * 空数组回到默认: 旧版的语义是「一个都不选 = 全显示」, 存下的空数组不能读成「什么都不显示」;
 * 一个都不选在本次打开内照样生效 (列表为空并提示), 刷新后回到默认.
 */
export function shownLogLevels(raw: unknown): LogLevel[] {
  if (!Array.isArray(raw)) return [...DEFAULT_SHOWN_LOG_LEVELS];
  const items: unknown[] = raw;
  const levels = LOG_LEVELS.filter((level) => items.includes(level));
  return levels.length > 0 ? levels : [...DEFAULT_SHOWN_LOG_LEVELS];
}
