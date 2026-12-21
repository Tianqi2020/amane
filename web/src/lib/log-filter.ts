// (fork) 系统页「日志」分页的筛选: 等级按钮选的是「显示哪些等级」(见 `lib/log-levels.ts`),
// 搜索框是 liqe 查询, 两者同时生效 (取交集).
import { filter, LiqeError, parse } from "liqe";
import type { LogLevel } from "@/lib/exhaustive-maps";
import type { LogEntry } from "@/stores/logs";

export interface LogFilterResult {
  items: LogEntry[];
  /** 查询写错时的提示; 此时只按等级筛, 不按查询筛. */
  queryError: string | null;
}

function matchesPlainText(entry: LogEntry, needle: string): boolean {
  return (
    entry.message.toLowerCase().includes(needle) || entry.source.toLowerCase().includes(needle)
  );
}

/**
 * 先按等级, 再按查询. 查询写不成 liqe 条件时给出语法错误并只按等级筛;
 * 单条记录求值时报 liqe 错误的 (如对非文本字段用了范围写法), 退回按消息与来源模糊匹配整段查询.
 */
export function filterLogEntries(
  entries: readonly LogEntry[],
  levels: readonly LogLevel[],
  query: string,
  unknownErrorMessage: string,
): LogFilterResult {
  const byLevel = entries.filter((e) => levels.includes(e.level));
  const q = query.trim();
  if (!q) return { items: byLevel, queryError: null };
  let ast: ReturnType<typeof parse>;
  try {
    ast = parse(q);
  } catch (err) {
    return {
      items: byLevel,
      queryError: err instanceof LiqeError ? err.message : unknownErrorMessage,
    };
  }
  const needle = q.toLowerCase();
  const items = byLevel.filter((entry) => {
    try {
      return filter(ast, [entry]).length > 0;
    } catch (err) {
      if (err instanceof LiqeError) return matchesPlainText(entry, needle);
      throw err;
    }
  });
  return { items, queryError: null };
}
