// (fork) 内容已在库: 页签叫法与页头措辞的分组 (纯计算).
import type {
  CompilationKind,
  ContentOverlapBrief,
  MovieCompilationHeadline,
  OverlapRelation,
} from "@/client/types.gen";

/** 「收录」页签按本片的种类叫: 重新剪辑是「剪自」, 短片合并是「收录的短片」. */
export function sourcesTabKey(kind: CompilationKind | null | undefined) {
  if (kind === "recut") return "sourcesRecut";
  return kind === "clips" ? "sourcesClips" : "sources";
}

/** 收录本片的全是重新剪辑时, 「被收录」页签叫「被剪成」. */
export function containersTabKey(allRecut: boolean) {
  return allRecut ? "containersRecut" : "containers";
}

/** `twin`: 重发对, 还没比过声纹. */
export type OverlapStatus = "candidate" | "same" | "possible" | "twin";

export interface OverlapGroup {
  relation: OverlapRelation;
  films: ContentOverlapBrief[];
}

export interface OverlapLine {
  /** `marked`: 本片内容在这些片里; `covering`: 本片包含了这些被标的片. */
  side: "marked" | "covering";
  status: OverlapStatus;
  groups: OverlapGroup[];
}

const STATUSES: readonly OverlapStatus[] = ["candidate", "same", "possible", "twin"];

function statusOf(item: ContentOverlapBrief): OverlapStatus {
  return item.presence === "possible" && item.relation === "reissue_of" ? "twin" : item.presence;
}

function linesOf(side: OverlapLine["side"], items: readonly ContentOverlapBrief[]): OverlapLine[] {
  return STATUSES.flatMap((status) => {
    const groups: OverlapGroup[] = [];
    for (const item of items) {
      if (statusOf(item) !== status) continue;
      const group = groups.find((known) => known.relation === item.relation);
      if (group) group.films.push(item);
      else groups.push({ relation: item.relation, films: [item] });
    }
    return groups.length > 0 ? [{ side, status, groups }] : [];
  });
}

/** 页头要写的几行, 证据强的在前; 两边互标的 (内容相同、重发对) 只写一次. */
export function overlapLines(
  detail: Pick<MovieCompilationHeadline, "overlaps" | "covering">,
): OverlapLine[] {
  const marked = detail.overlaps;
  const mutual = new Set(marked.map((item) => item.number));
  const covering = detail.covering.filter((item) => {
    const status = statusOf(item);
    return !((status === "same" || status === "twin") && mutual.has(item.number));
  });
  return [...linesOf("marked", marked), ...linesOf("covering", covering)];
}

/** 写进弃置记录的原因与评价: 固定中文, 不随界面语言变 (原因会并进弃置原因预设, 评价留在记录里). */
export const DISCARD_REASON = "内容已在库";

const DISCARD_PHRASES: Record<OverlapRelation, (films: string) => string> = {
  recut_of: (films) => `剪自 ${films}`,
  excerpt_of: (films) => `内容在 ${films} 里`,
  included_in: (films) => `被 ${films} 收录`,
  reissue_of: (films) => `内容在 ${films} 里`,
};

export function discardComment(line: OverlapLine): string {
  const numbers = (films: ContentOverlapBrief[]) => films.map((film) => film.number).join("、");
  if (line.status === "same") {
    return `与 ${numbers(line.groups.flatMap((group) => group.films))} 内容相同`;
  }
  return line.groups
    .map((group) => DISCARD_PHRASES[group.relation](numbers(group.films)))
    .join(", ");
}
