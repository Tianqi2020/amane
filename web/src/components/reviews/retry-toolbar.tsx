import { Button, Group, Progress, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { SelectionBar } from "@/components/common/selection-bar";
import type { NfoRetryItemKind } from "@/client/types.gen";
import { confirm } from "@/lib/confirm";
import type { ReviewRetry } from "./use-review-retry";

/** 工具栏右侧的「重试全部待审」. */
export function RetryAllButton({
  retry,
  kind,
  onAccepted,
}: {
  retry: ReviewRetry;
  kind: NfoRetryItemKind;
  /** 请求被接受后 (失败时不调用): 清空选择. */
  onAccepted: () => void;
}) {
  const { t } = useTranslation(["nfoReviews", "common"]);

  async function retryAll() {
    const ok = await confirm({
      title: t("retry.all"),
      message: t("retry.confirmAll"),
      confirmLabel: t("retry.button"),
      danger: false,
    });
    if (!ok) return;
    retry.retry({ all_pending: true, kind }, onAccepted);
  }

  return (
    <Button size="sm" variant="default" disabled={retry.submitting} onClick={() => void retryAll()}>
      {t("retry.all")}
    </Button>
  );
}

/** 待审列表上方的批量条 (「重试所选」) 与后台批量的进度、停止按钮. */
export function RetryToolbar({
  retry,
  kind,
  selected,
  onAccepted,
}: {
  retry: ReviewRetry;
  kind: NfoRetryItemKind;
  selected: readonly number[];
  /** 请求被接受后 (失败时不调用): 清空选择. */
  onAccepted: () => void;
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

  return (
    <Group gap="sm" align="center">
      <SelectionBar count={selected.length}>
        <Button
          size="xs"
          variant="light"
          disabled={selected.length === 0 || retry.submitting}
          onClick={retrySelected}
        >
          {t("retry.selected")}
        </Button>
      </SelectionBar>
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
