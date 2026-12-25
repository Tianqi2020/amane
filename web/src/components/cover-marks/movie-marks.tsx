// (fork) 影片封面上各标记的内容. 显示在哪、什么样子见 lib/cover-marks/registry.ts.
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import type { MetadataListItem } from "@/client/types.gen";
import {
  type FilePhaseLike,
  mediaChips,
  mosaicChips,
  type PhaseChipKey,
} from "@/components/media/file-phase-badges";
import { compilationMark } from "@/components/compilation/compilation-badges";
import { completenessMark } from "@/components/media/completeness-badge";
import { performerFlagMark } from "@/components/media/performer-flag-hint";
import type { CoverMarkId } from "@/lib/cover-marks/registry";
import { exhaustiveRecord } from "@/lib/exhaustive";
import { ageAtRelease } from "@/lib/format-birthday";
import { formatReleaseYearMonth } from "@/lib/format-release";
import type { CoverMarkContents } from "./cover-marks";

const PHASE_MARK = exhaustiveRecord<PhaseChipKey>()({
  sub: "subtitle",
  cen: "censored",
  u: "uncensored",
  crack: "cracked",
  leak: "leaked",
  def: "definition",
} as const satisfies Record<PhaseChipKey, CoverMarkId<"movie">>);

/** 马赛克、中字与分辨率; 详情页的封面只有这几个. */
export function phaseMarks(
  phase: FilePhaseLike | null | undefined,
  t: TFunction<"metadata">,
): CoverMarkContents<"movie"> {
  const marks: CoverMarkContents<"movie"> = {};
  if (phase == null) return marks;
  for (const chip of [...mosaicChips(phase, t), ...mediaChips(phase, t)]) {
    marks[PHASE_MARK[chip.key]] = { label: chip.label };
  }
  return marks;
}

/** 海报卡的全部标记. */
export function useMovieMarks(
  item: MetadataListItem,
  /** 演员页的出演墙: 按发行日标出当时年龄. */
  actorBirthday: string | null | undefined,
): CoverMarkContents<"movie"> {
  const { t } = useTranslation("metadata");
  const age = ageAtRelease(actorBirthday, item.release);
  const release = formatReleaseYearMonth(item.release);
  const missing = completenessMark(item, t);
  const score = item.score == null ? null : item.score.toFixed(2);
  const personal = item.user_rating != null;
  return {
    ...phaseMarks(item.file_phase, t),
    performer_flag: performerFlagMark(item.performer_flag, "movie", t),
    compilation: compilationMark(item.compilation, t),
    held: item.held && { label: t("hold.title") },
    ...(missing && { [missing.id]: missing.content }),
    discarded: item.discarded_at ? { label: t("discard.badge") } : null,
    vr: item.vr && { label: t("detail.fields.vr") },
    score: score !== null && !personal && { label: score },
    my_score: score !== null && personal && { label: score, title: t("columns.scorePersonal") },
    age: age != null && { label: t("actors.ageShort", { age }) },
    release: release ? { label: release } : null,
  };
}
