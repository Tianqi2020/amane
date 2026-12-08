import { Stack, Text } from "@mantine/core";
import type { TFunction } from "i18next";
import type { ReactNode } from "react";
import type {
  FileMarksImageCounts,
  FileMarksNfoCounts,
  MediaBatchUpdateFileMarksResponse,
} from "@/client/types.gen";

/** 失败视频最多列出的条数, 其余折成「等 N 条」. */
const MAX_FAILURES = 5;

/** NFO 桶里属于「需要留意」的; changed / unchanged 以外都算. */
const NFO_PROBLEMS: ReadonlyArray<keyof FileMarksNfoCounts> = [
  "no_nfo",
  "ambiguous",
  "skipped_link",
  "failed",
];
const IMAGE_PROBLEMS: ReadonlyArray<keyof FileMarksImageCounts> = [
  "skipped_no_source",
  "skipped_no_target",
  "skipped_watermark_off",
  "skipped_link",
  "skipped_unbound",
  "failed",
];
const NFO_ORDER: ReadonlyArray<keyof FileMarksNfoCounts> = [
  "changed",
  "unchanged",
  ...NFO_PROBLEMS,
];
const IMAGE_ORDER: ReadonlyArray<keyof FileMarksImageCounts> = [
  "updated",
  "unchanged",
  ...IMAGE_PROBLEMS,
];

function basename(path: string): string {
  return path.split(/[\\/]/).pop() ?? path;
}

/** 把非零的桶拼成「已更新 3, 未变 1」. */
function joinBuckets<K extends string>(
  counts: Partial<Record<K, number>>,
  order: ReadonlyArray<K>,
  label: (key: K, num: number) => string,
): string {
  return order
    .flatMap((key) => {
      const num = counts[key] ?? 0;
      return num > 0 ? [label(key, num)] : [];
    })
    .join(", ");
}

export interface FileMarksNotice {
  message: ReactNode;
  /** 有失败 / 不唯一 / 没有 NFO / 跳过时为 true, 通知用黄色. */
  warn: boolean;
}

/** 「更新文件标记」的结果通知: NFO 与图片各一行, 非零桶才列, 失败视频另列文件名与首条原因. */
export function buildFileMarksNotice(
  data: MediaBatchUpdateFileMarksResponse,
  t: TFunction<readonly ["library", "common"]>,
): FileMarksNotice {
  const nfoLine = joinBuckets(data.nfo_counts, NFO_ORDER, (key, num) =>
    t(`library:fileMarks.nfo.${key}`, { num }),
  );
  const imageLine = joinBuckets(data.image_counts, IMAGE_ORDER, (key, num) =>
    t(`library:fileMarks.image.${key}`, { num }),
  );
  const warn =
    NFO_PROBLEMS.some((key) => (data.nfo_counts[key] ?? 0) > 0) ||
    IMAGE_PROBLEMS.some((key) => (data.image_counts[key] ?? 0) > 0) ||
    data.missing.length > 0;

  const failures = data.results.filter((r) => r.nfo === "failed" || r.images === "failed");
  const shown = failures.slice(0, MAX_FAILURES);
  const lines: string[] = [];
  if (nfoLine) lines.push(t("library:fileMarks.nfoLine", { text: nfoLine }));
  if (imageLine) lines.push(t("library:fileMarks.imageLine", { text: imageLine }));
  if (data.missing.length > 0)
    lines.push(t("library:fileMarks.missing", { num: data.missing.length }));

  const message = (
    <Stack gap={2}>
      {lines.length === 0 && <Text size="sm">{t("library:fileMarks.nothing")}</Text>}
      {lines.map((line) => (
        <Text key={line} size="sm">
          {line}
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
          {t("library:fileMarks.moreFailures", { num: failures.length - shown.length })}
        </Text>
      )}
    </Stack>
  );
  return { message, warn };
}
