import type { DownloadBrief, SeriesWorkStatus } from "@/client/types.gen";

/** 角标种类 (文案见 forum.json `download.badge.*`). */
export type DownloadBadgeKind = "pending" | "has_links" | "not_found" | "redownload";

/** 按钮种类: add 加入下载 / redownload 重新下载 / cancel 取消下载 (进行中) / archived 置灰 (115 上有存档) / none 不出按钮. */
export type DownloadActionKind = "add" | "redownload" | "cancel" | "archived" | "on_cloud" | "none";

export interface DownloadUi {
  badge: DownloadBadgeKind | null;
  action: DownloadActionKind;
  /** 角标 / 按钮管的是这个番号 (版本卡指向原片的番号). */
  target: string;
}

export interface DownloadUiInput {
  number: string;
  status: SeriesWorkStatus;
  discarded: boolean;
  /** 弃置了且 115 上有存档. */
  archived?: boolean;
  /** 没弃置, 115 上有视频或压缩包. */
  cloudOnly?: boolean;
  download: DownloadBrief | null | undefined;
}

/**
 * 一部作品 (按它自己的番号) 的下载角标与按钮, 规则 (用户 12-18):
 * - 片库里已有视频 (owned): 不出按钮、不出角标 (进行中的请求下次对账会转为已完成);
 * - 进行中的请求: 角标按状态 (待下载 / 有链接 / 没找到), 弃置后重下的另标「重下」; 按钮是「取消下载」;
 * - 弃置了且 115 上有存档: 算已拥有 (用户 12-28), 「重新下载」置灰, 提示用「撤销弃置」取回;
 * - 只有资料且弃置: 按钮「重新下载」, 不出角标 (「已弃置」由影片状态的标记说); 其余 (没有片 / 只有资料): 按钮「加入下载」.
 */
export function downloadUi(input: DownloadUiInput): DownloadUi {
  const { number, status, discarded, archived, cloudOnly, download } = input;
  const base = { target: number };
  if (status === "owned") return { ...base, badge: null, action: "none" };
  if (download?.status === "active") {
    const badge: DownloadBadgeKind =
      download.kind === "redownload"
        ? "redownload"
        : download.state === "has_links"
          ? "has_links"
          : download.state === "not_found"
            ? "not_found"
            : "pending";
    return { ...base, badge, action: "cancel" };
  }
  if (archived) return { ...base, badge: null, action: "archived" };
  if (cloudOnly) return { ...base, badge: null, action: "on_cloud" };
  if (discarded) return { ...base, badge: null, action: "redownload" };
  return { ...base, badge: null, action: "add" };
}

interface WorkLike {
  number: string;
  kind: string;
  status: SeriesWorkStatus;
  discarded?: boolean;
  archived?: boolean;
  cloud_only?: boolean;
  edition_of?: string | null;
  download?: DownloadBrief | null;
}

/**
 * 系列作品卡用: 版本卡 (kind = edition) 不单独加入 —— 原片在库不出按钮, 原片不在库显示原片的下载状态;
 * 重发、分割、合集按自己的番号加入. 原片不在清单里时 (找不到) 不出按钮.
 */
export function workDownloadUi(work: WorkLike, byNumber?: Map<string, WorkLike>): DownloadUi {
  if (work.kind === "edition" && work.edition_of) {
    const original = byNumber?.get(work.edition_of);
    if (!original) return { target: work.edition_of, badge: null, action: "none" };
    return downloadUi({
      number: original.number,
      status: original.status,
      discarded: original.discarded ?? false,
      archived: original.archived,
      cloudOnly: original.cloud_only,
      download: original.download,
    });
  }
  return downloadUi({
    number: work.number,
    status: work.status,
    discarded: work.discarded ?? false,
    archived: work.archived,
    cloudOnly: work.cloud_only,
    download: work.download,
  });
}
