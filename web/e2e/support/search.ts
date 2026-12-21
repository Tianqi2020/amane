/**
 * 按 TanStack Router 默认的地址写法拼查询串: 非字符串的值写成 JSON; 字符串本身能被当成 JSON 读出别的类型时
 * (如 "true"、"12") 也加引号, 免得读回来变成布尔或数字. 与前端自己导航时写出的地址一致.
 */
export function toSearch(params: Record<string, unknown>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined) continue;
    query.set(
      key,
      typeof value === "string" && !looksLikeJson(value) ? value : JSON.stringify(value),
    );
  }
  const text = query.toString();
  return text === "" ? "" : `?${text}`;
}

function looksLikeJson(text: string): boolean {
  try {
    JSON.parse(text);
    return true;
  } catch {
    return false;
  }
}
