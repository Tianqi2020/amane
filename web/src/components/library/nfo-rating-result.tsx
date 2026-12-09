import { Stack, Text } from "@mantine/core";
import type { TFunction } from "i18next";
import type { ReactNode } from "react";
import type { MediaBatchUpdateNfoRatingResponse, NfoRatingCounts } from "@/client/types.gen";

/** 失败视频最多列出的条数, 其余折成「等 N 条」. */
const MAX_FAILURES = 5;

/** 需要留意的桶; changed / unchanged 以外都算. */
const PROBLEMS: ReadonlyArray<keyof NfoRatingCounts> = [
  "no_nfo",
  "ambiguous",
  "skipped_link",
  "skipped_unbound",
  "skipped_no_rating",
  "failed",
];
const ORDER: ReadonlyArray<keyof NfoRatingCounts> = ["changed", "unchanged", ...PROBLEMS];

function basename(path: string): string {
  return path.split(/[\\/]/).pop() ?? path;
}

export interface NfoRatingNotice {
  message: ReactNode;
  /** 有失败 / 跳过 / 没有 NFO 时为 true, 通知用黄色. */
  warn: boolean;
}

/** 「按新评分更新 NFO」的结果通知: 非零桶才列, 失败视频另列文件名与首条原因. */
export function buildNfoRatingNotice(
  data: MediaBatchUpdateNfoRatingResponse,
  t: TFunction<readonly ["library", "common"]>,
): NfoRatingNotice {
  const line = ORDER.flatMap((key) => {
    const num = data.counts[key] ?? 0;
    return num > 0 ? [t(`library:nfoRating.${key}`, { num })] : [];
  }).join(", ");
  const warn = PROBLEMS.some((key) => (data.counts[key] ?? 0) > 0) || data.missing.length > 0;

  const failures = data.results.filter((r) => r.nfo === "failed");
  const shown = failures.slice(0, MAX_FAILURES);
  const lines: string[] = [];
  if (line) lines.push(line);
  if (data.missing.length > 0)
    lines.push(t("library:nfoRating.missing", { num: data.missing.length }));

  const message = (
    <Stack gap={2}>
      {lines.length === 0 && <Text size="sm">{t("library:nfoRating.nothing")}</Text>}
      {lines.map((text) => (
        <Text key={text} size="sm">
          {text}
        </Text>
      ))}
      {shown.map((item) => (
        <Text key={item.path} size="xs" c="dimmed">
          {basename(item.path)}
          {item.notes && item.notes.length > 0 ? `: ${item.notes[0]}` : ""}
        </Text>
      ))}
      {failures.length > shown.length && (
        <Text size="xs" c="dimmed">
          {t("library:nfoRating.moreFailures", { num: failures.length - shown.length })}
        </Text>
      )}
    </Stack>
  );
  return { message, warn };
}
