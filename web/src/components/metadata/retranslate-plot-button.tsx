import { Button } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLanguage } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { listMetadataQueryKey } from "@/client/@tanstack/react-query.gen";
import { retranslateUntranslated } from "@/client/sdk.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

interface RetranslatePlotButtonProps {
  /** 取要处理的影片 id: 选中的, 或当前筛选范围的 (可异步分页取回). */
  resolveIds: () => Promise<number[]> | number[];
  label: string;
  disabled?: boolean;
  onSubmitted?: () => void;
}

/**
 * 补译简介 (台账 Q211): 先预演统计「简介仍是日文」的件数, 确认框写明件数后再提交 `POST /api/tasks/retranslate`
 * (复用各站快照, 只重译没缓存的; 简介不需要翻译的影片自动略过).
 */
export function RetranslatePlotButton({
  resolveIds,
  label,
  disabled,
  onSubmitted,
}: RetranslatePlotButtonProps) {
  const { t } = useTranslation("metadata");
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);

  async function run() {
    setBusy(true);
    try {
      const ids = await resolveIds();
      const dry = await retranslateUntranslated({
        body: { metadata_ids: ids, dry_run: true },
        throwOnError: true,
      });
      // 补译按文件提交; 对用户一律按影片算 (同一影片多个文件只算一部)
      const matched = new Set(dry.data.numbers).size;
      if (matched === 0) {
        notifications.show({ message: t("retranslate.none"), color: "blue" });
        return;
      }
      const ok = await confirm({
        title: t("retranslate.confirmTitle"),
        message: t("retranslate.confirmDesc", { count: matched, selected: ids.length }),
        confirmLabel: t("retranslate.confirm"),
        danger: false,
      });
      if (!ok) return;
      const res = await retranslateUntranslated({
        body: { metadata_ids: ids },
        throwOnError: true,
      });
      notifications.show({
        message: t("retranslate.started", {
          count: new Set(dry.data.numbers).size,
          submitted: res.data.submitted,
        }),
        color: "blue",
      });
      void queryClient.invalidateQueries({ queryKey: listMetadataQueryKey() });
      onSubmitted?.();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("retranslate.failed")),
        color: "red",
      });
    } finally {
      setBusy(false);
    }
  }

  return (
    <Button
      size="xs"
      variant="light"
      leftSection={<IconLanguage size={14} />}
      loading={busy}
      disabled={disabled}
      onClick={() => void run()}
    >
      {label}
    </Button>
  );
}
