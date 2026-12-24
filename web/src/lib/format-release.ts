/** 发行日 → 年月 (YYYY-MM); 仅有年份时返回 YYYY; 无法解析则原样返回. */
export function formatReleaseYearMonth(release: string | null | undefined): string | null {
  if (!release) return null;
  const trimmed = release.trim();
  if (!trimmed) return null;
  const match = /^(\d{4})(?:[-/.](\d{1,2}))?/.exec(trimmed);
  if (!match) return trimmed;
  const year = match[1];
  const month = match[2];
  if (!month) return year;
  return `${year}-${month.padStart(2, "0")}`;
}

/**
 * (fork) 系列清单作品卡片上的日期: 在库的显示影片自己的发行日; 否则有官方发售日就显示它;
 * 都没有时清单给的是配信开始日, `delivery` 为真, 页面写明「配信开始」.
 */
export function seriesWorkRelease(work: {
  release?: string | null;
  official_release?: string | null;
  library_release?: string | null;
}): { date: string; delivery: boolean } | null {
  const released = formatReleaseYearMonth(work.library_release ?? work.official_release);
  if (released) return { date: released, delivery: false };
  const listed = formatReleaseYearMonth(work.release);
  return listed ? { date: listed, delivery: true } : null;
}
