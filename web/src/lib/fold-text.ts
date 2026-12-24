/** (fork) 搜索比对用的写法: 全角转半角、不分大小写、去掉首尾空白并把连续空白并成一个. */
export function foldText(value: string): string {
  return value.normalize("NFKC").toLowerCase().replace(/\s+/g, " ").trim();
}
