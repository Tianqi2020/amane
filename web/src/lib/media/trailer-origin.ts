// (fork) 预告片来自备用来源时要标出来: 网页存档的副本 (带清晰度) 或 javdb (可能有水印).
const ARCHIVE_PREFIX = "https://web.archive.org/web/id_/";
const JAVDB_HOSTS = ["jdbstatic.com", "javdb.com"];
// DMM 文件名的档位后缀 (与后端 ``utils/trailer_quality.py`` 一致, 只列低清的)
const LOW_TIERS: Record<string, number> = { sm: 240, dm: 360 };

export type TrailerOrigin = { kind: "archive"; lines: number | null } | { kind: "javdb" };

export function trailerOrigin(url: string | null | undefined): TrailerOrigin | null {
  if (!url) return null;
  if (url.startsWith(ARCHIVE_PREFIX)) {
    const tier = /(?:\d|_)(sm|dm)(?:_[wsn])?\.mp4$/.exec(url.toLowerCase())?.[1];
    return { kind: "archive", lines: tier ? LOW_TIERS[tier] : null };
  }
  try {
    const host = new URL(url).hostname.toLowerCase();
    return JAVDB_HOSTS.some((h) => host === h || host.endsWith(`.${h}`)) ? { kind: "javdb" } : null;
  } catch {
    return null;
  }
}
