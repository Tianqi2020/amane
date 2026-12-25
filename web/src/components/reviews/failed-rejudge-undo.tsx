import { Button, Tooltip } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { useRejudgeLogCount, useUndoRejudgeTask } from "./use-rejudge";

/** (fork) 中途失败、取消或续做时过期的重审任务: 已经改过的行 (日志还没撤销的) 按任务整批撤销; 没有日志不显示. */
export function FailedRejudgeUndo({ taskId }: { taskId: number }) {
  const { t } = useTranslation("nfoReviews");
  const rows = useRejudgeLogCount(taskId);
  const undo = useUndoRejudgeTask();
  if (rows === 0) return null;
  return (
    <Tooltip label={t("rejudge.undoTask.hint")} multiline maw={320}>
      <Button
        size="compact-xs"
        variant="light"
        color="gray"
        w="fit-content"
        loading={undo.undoing}
        onClick={() => undo.undoTask(taskId)}
      >
        {t("rejudge.undoTask.button", { num: rows })}
      </Button>
    </Tooltip>
  );
}
