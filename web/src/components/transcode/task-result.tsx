// (fork) 任务页里「替换片库里的旧文件」的结果.
import { Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { TranscodeReplaceResult } from "@/client/types.gen";
import { toneColor } from "@/lib/ui-colors";

/** 没换成的最多列几条, 其余只给件数. */
const MAX_PROBLEMS = 10;

export function TranscodeReplaceCounts({ result }: { result: TranscodeReplaceResult }) {
  const { t } = useTranslation("transcode");
  const problems = result.problems ?? [];
  return (
    <Stack gap={4}>
      <Text size="xs" c="dimmed">
        {t(result.restore === true ? "result.restored" : "result.replaced", {
          count: result.replaced ?? 0,
          total: result.total ?? 0,
        })}
      </Text>
      {(result.saved ?? 0) > 0 && (
        <Text size="xs" c="dimmed">
          {t("result.saved", { count: result.saved ?? 0 })}
        </Text>
      )}
      {(result.notes ?? []).map((note) => (
        <Text key={note} size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {note}
        </Text>
      ))}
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
    </Stack>
  );
}
