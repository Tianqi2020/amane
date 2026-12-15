import { Button, Group, Progress, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { NfoRetryItemKind } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import type { ReviewRetry } from "./use-review-retry";

/** 待审列表上方的「重试所选 / 重试全部待审」与后台批量的进度、停止按钮. */
export function RetryToolbar({
  retry,
  kind,
  selected,
  onAccepted,
  extra,
}: {
  retry: ReviewRetry;
  kind: NfoRetryItemKind;
  selected: readonly number[];
  /** 请求被接受后 (失败时不调用): 清空选择. */
  onAccepted: () => void;
  /** 与「重试」放进同一组的其它按钮 (如「重审」). */
  extra?: ReactNode;
}) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const { progress } = retry;

  function retrySelected() {
    retry.retry(
      kind === "field"
        ? { field_review_ids: [...selected] }
        : { identity_review_ids: [...selected] },
      onAccepted,
    );
  }

  async function retryAll() {
    const ok = await confirm({
      title: t("retry.all"),
      message: t("retry.confirmAll"),
      confirmLabel: t("retry.button"),
    });
    if (!ok) return;
    retry.retry({ all_pending: true, kind }, onAccepted);
  }

  return (
    <Group gap="sm" align="center">
      <Button
        size="xs"
        variant="light"
        disabled={selected.length === 0 || retry.submitting}
        onClick={retrySelected}
      >
        {t("retry.selected", { num: selected.length })}
      </Button>
      <Button
        size="xs"
        variant="default"
        disabled={retry.submitting}
        onClick={() => void retryAll()}
      >
        {t("retry.all")}
      </Button>
      {extra}
      {progress != null && (
        <Group gap="xs" align="center">
          <Progress
            w={160}
            size="sm"
            animated
            value={progress.total > 0 ? (progress.done / progress.total) * 100 : 0}
          />
          <Text size="xs" c="dimmed">
            {t("retry.progress", { done: progress.done, total: progress.total })}
          </Text>
          <Button
            size="compact-xs"
            variant="default"
            color="red"
            loading={retry.cancelling}
            onClick={retry.cancel}
          >
            {t("retry.stop")}
          </Button>
        </Group>
      )}
    </Group>
  );
}
