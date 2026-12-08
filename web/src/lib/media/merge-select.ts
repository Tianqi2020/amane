/** 某字段在某个来源上有值的条目 (只用到来源名). */
interface SourceEntry {
  source: string;
}

/**
 * 整列采用: 对 `source` 有值的每个字段, 返回「字段 -> source」的选择.
 * 当前有效来源已是 `source` 的字段不写入, 以保持「已修改 N 个字段」的计数口径.
 * @param fieldData 字段 -> 各来源条目 (仅含有值的来源)
 * @param effective 字段 -> 当前有效来源 (含未应用的选择)
 */
export function selectAllFromSource(
  source: string,
  fieldData: Readonly<Record<string, readonly SourceEntry[] | undefined>>,
  effective: Readonly<Record<string, string | undefined>>,
): Record<string, string> {
  const picked: Record<string, string> = {};
  for (const [field, entries] of Object.entries(fieldData)) {
    if (!entries?.some((e) => e.source === source)) continue;
    if (effective[field] === source) continue;
    picked[field] = source;
  }
  return picked;
}
