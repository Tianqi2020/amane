import { Button } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { RejudgeKind } from "@/client/types.gen";
import { RejudgePreviewModal } from "./rejudge-preview-modal";
import { useRejudge } from "./use-rejudge";

/**
 * 「重审」按钮: 按现行规则把本类已有待审行重新判一遍. 点击先预估 (不改库), 在确认框里看过再执行.
 * 放进各审核 tab 的 `ReviewTabLayout` toolbar, 只在待审视图显示.
 */
export function RejudgeButton({
  kind,
  size = "xs",
  label,
}: {
  kind: RejudgeKind;
  size?: "xs" | "sm";
  /** 同一页有两个重审按钮时区分用 (默认「重审」). */
  label?: string;
}) {
  const { t } = useTranslation("nfoReviews");
  const [opened, setOpened] = useState(false);
  const rejudge = useRejudge(kind);
  return (
    <>
      <Button
        size={size}
        variant="default"
        title={t("rejudge.hint")}
        loading={rejudge.estimating || rejudge.running}
        onClick={() => rejudge.estimate(() => setOpened(true))}
      >
        {label ?? t("rejudge.button")}
      </Button>
      <RejudgePreviewModal
        opened={opened}
        onClose={() => {
          setOpened(false);
          rejudge.clearError();
        }}
        kind={kind}
        preview={rejudge.preview}
        submitting={rejudge.submitting}
        error={rejudge.error}
        onConfirm={(opts) => {
          rejudge.execute(opts);
          setOpened(false);
        }}
      />
    </>
  );
}
