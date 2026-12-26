/**
 * 接口时间戳的本地日期 (YYYY-MM-DD). 不带时区的按 UTC 解释.
 * 只用于时间戳; 发行日这类纯日期没有时区, 原样显示, 不要走这里.
 */
export function localDate(value: string): string {
  const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? value : `${value.replace(" ", "T")}Z`;
  const date = new Date(zoned);
  if (Number.isNaN(date.getTime())) return value.slice(0, 10);
  const two = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`;
}
