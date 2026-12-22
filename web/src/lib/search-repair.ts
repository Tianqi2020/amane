/** (fork) 网址查询参数不符合页面声明时的修复: 只处理出错的参数, 其余筛选条件保留. */

type Search = Record<string, unknown>;

export interface SearchRepair {
  search: Search;
  /** 被丢弃的参数名; 只改了写法 (true → "true") 的不算. */
  dropped: string[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

/** 从校验错误里取出错的参数名. 取不出 (不是逐参数的错误) 时返回空数组. */
export function invalidSearchKeys(cause: unknown): string[] {
  if (!isRecord(cause) || !Array.isArray(cause.issues)) return [];
  const keys = cause.issues.flatMap((issue: unknown) => {
    const first: unknown = isRecord(issue) && Array.isArray(issue.path) ? issue.path[0] : undefined;
    const key = isRecord(first) ? first.key : first;
    return typeof key === "string" ? [key] : [];
  });
  return [...new Set(keys)];
}

/**
 * 给出修复后的参数; 没有可修的 (参数已空) 返回 null.
 *
 * 手写网址里的 `true` 与数字按 JSON 解析成布尔与数值, 而多数筛选参数声明为字符串枚举,
 * 因此先改写成字符串再试一次, 仍不合法时才丢弃. 每次修复都让参数更少或更接近字符串, 不会反复.
 */
export function repairSearch(search: Search, invalidKeys: readonly string[]): SearchRepair | null {
  const present = invalidKeys.filter((key) => search[key] !== undefined);
  if (present.length === 0) {
    const dropped = Object.keys(search);
    return dropped.length === 0 ? null : { search: {}, dropped };
  }
  const next: Search = { ...search };
  const dropped: string[] = [];
  for (const key of present) {
    const value = search[key];
    if (typeof value === "boolean" || typeof value === "number") {
      next[key] = String(value);
    } else {
      delete next[key];
      dropped.push(key);
    }
  }
  return { search: next, dropped };
}
