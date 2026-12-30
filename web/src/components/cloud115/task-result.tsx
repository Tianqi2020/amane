// (fork) 任务页里盘点 / 整理 115 的结果.
import { Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { Cloud115ApplyResult, Cloud115ScanResult } from "@/client/types.gen";
import { toneColor } from "@/lib/ui-colors";
import { useStoppedLabel } from "./format";

/** 出错的逐项说明最多列几条, 其余只给件数. */
const MAX_PROBLEMS = 10;

function Stopped({ reason }: { reason: string }) {
  const label = useStoppedLabel();
  return (
    <Text size="sm" c={toneColor(reason === "limit" ? "neutral" : "danger")}>
      {label(reason)}
    </Text>
  );
}

export function Cloud115ScanCounts({ result }: { result: Cloud115ScanResult }) {
  const { t } = useTranslation("cloud115");
  return (
    <Stack gap={4}>
      {result.stopped != null && <Stopped reason={result.stopped} />}
      <Text size="xs" c="dimmed">
        {t(result.finished === true ? "result.scanFinished" : "result.scanUnfinished", {
          dirs: result.dirs_listed ?? 0,
          entries: result.entries_seen ?? 0,
        })}
      </Text>
    </Stack>
  );
}

export function Cloud115ApplyCounts({ result }: { result: Cloud115ApplyResult }) {
  const { t } = useTranslation("cloud115");
  const problems = result.problems ?? [];
  const parts = [
    { key: "restored", value: result.restored },
    { key: "deleted", value: result.deleted },
    { key: "moved", value: result.moved },
    { key: "copied", value: result.copied },
    { key: "renamed", value: result.renamed },
    { key: "dirsCreated", value: result.dirs_created },
    { key: "dirsRemoved", value: result.dirs_removed },
    { key: "skipped", value: result.skipped },
    { key: "failed", value: result.failed },
    { key: "remaining", value: result.remaining },
  ] as const;
  const shown = parts.filter((part) => (part.value ?? 0) > 0);
  return (
    <Stack gap={4}>
      {result.stopped != null && <Stopped reason={result.stopped} />}
      {result.undo_batch != null && <Text size="sm">{t("result.undo")}</Text>}
      <Text size="xs" c="dimmed">
        {shown.length === 0
          ? t("result.nothing")
          : shown.map((part) => t(`result.${part.key}`, { count: part.value ?? 0 })).join(", ")}
      </Text>
      {problems.slice(0, MAX_PROBLEMS).map((problem) => (
        <Text key={problem} size="xs" c={toneColor("warning")} style={{ overflowWrap: "anywhere" }}>
          {problem}
        </Text>
      ))}
      {problems.length > MAX_PROBLEMS && (
        <Text size="xs" c="dimmed">
          {t("result.moreProblems", { count: problems.length - MAX_PROBLEMS })}
        </Text>
      )}
      {result.unseen_paths?.map((path) => (
        <Text key={path} size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {path}
        </Text>
      ))}
    </Stack>
  );
}
