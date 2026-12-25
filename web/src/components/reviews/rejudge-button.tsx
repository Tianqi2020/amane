import { Button, Group, Text, Tooltip } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { RejudgeKind } from "@/client/types.gen";
import { RejudgePreviewModal } from "./rejudge-preview-modal";
import { useRejudge, useUndoRejudgeTask } from "./use-rejudge";

/**
 * 「重审」按钮: 按现行规则把待审行重新判一遍. 点击先预估 (不改库), 在确认框里看过再执行;
 * 执行完在旁边给「撤销本次重审」(整批撤销, 确认框写明件数).
 * 放进各审核 tab 的 `ReviewTabLayout` toolbar, 只在待审视图显示.
 * 给 `metadataIds` 时只重审这些影片的待审行 (影片页 / 落盘前确认选中的影片), 提示文字随之改成该范围.
 */
export function RejudgeButton({
  kind,
  size = "sm",
  label,
  metadataIds,
  scope = "all",
}: {
  kind: RejudgeKind;
  size?: "xs" | "sm";
  /** 同一页有两个重审按钮时区分用 (默认「重审」). */
  label?: string;
  metadataIds?: readonly number[];
  /** 提示文字的范围: all = 本类全部待审; film = 这部影片; selected = 选中的影片. */
  scope?: "all" | "film" | "selected";
}) {
  const { t } = useTranslation("nfoReviews");
  const [opened, setOpened] = useState(false);
  const rejudge = useRejudge(kind, metadataIds != null ? { metadataIds } : undefined);
  const undo = useUndoRejudgeTask();
  const hint = t(`rejudge.hint.${scope}`);
  return (
    <>
      <Group gap="xs" wrap="nowrap">
        <Tooltip label={hint} multiline maw={320}>
          <Button
            size={size}
            variant="default"
            loading={rejudge.estimating || rejudge.running}
            onClick={() => rejudge.estimate(() => setOpened(true))}
          >
            {label ?? t("rejudge.button")}
          </Button>
        </Tooltip>
        {rejudge.backgroundSeconds != null && (
          <Text size="xs" c="dimmed">
            {t("rejudge.preview.background", { seconds: rejudge.backgroundSeconds })}
          </Text>
        )}
        {rejudge.finished != null && rejudge.finished.applied > 0 && (
          <Tooltip label={t("rejudge.undoTask.hint")} multiline maw={320}>
            <Button
              size={size}
              variant="subtle"
              color="gray"
              loading={undo.undoing}
              onClick={() => {
                const taskId = rejudge.finished?.taskId;
                if (taskId != null) undo.undoTask(taskId);
              }}
            >
              {t("rejudge.undoTask.button", { num: rejudge.finished.applied })}
            </Button>
          </Tooltip>
        )}
      </Group>
      <RejudgePreviewModal
        opened={opened}
        onClose={() => {
          setOpened(false);
          rejudge.clearError();
        }}
        kind={kind}
        hint={hint}
        preview={rejudge.preview}
        submitting={rejudge.submitting}
        expanding={rejudge.estimating}
        error={rejudge.error}
        onExpandAll={() => rejudge.estimate(undefined, true)}
        onConfirm={(opts) => {
          rejudge.dismissFinished();
          rejudge.execute(opts);
          setOpened(false);
        }}
      />
    </>
  );
}
