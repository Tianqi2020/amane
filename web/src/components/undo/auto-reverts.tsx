/** (fork) 程序自动处理的整批撤销: 自动占位图裁决、兜底失败行自动结案、一次刮削撤回的演员别名与字段. */

import { Button, Group, Menu } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconChevronDown } from "@tabler/icons-react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import {
  revertRescueFilledMutation,
  revertWithdrawBatchMutation,
  undoAutoRuleMutation,
} from "@/client/@tanstack/react-query.gen";
import { listRescueFilled, previewAutoRuleUndo } from "@/client/sdk.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { toneColor } from "@/lib/ui-colors";

const RULES = ["calibrated", "same_as_other_site", "shared_url"] as const;

function useRevertToast() {
  const { t } = useTranslation("undo");
  const queryClient = useQueryClient();
  return {
    onSuccess: (message: string) => {
      notifications.show({ message, color: toneColor("success") });
      void queryClient.invalidateQueries();
    },
    onError: (error: unknown) =>
      notifications.show({
        message: extractErrorMessage(error, t("failed")),
        color: toneColor("danger"),
      }),
  };
}

async function ask(title: string, message: string, label: string) {
  return confirm({ title, message, confirmLabel: label, danger: false });
}

export function AutoReverts() {
  const { t } = useTranslation("undo");
  const toast = useRevertToast();
  const placeholders = useMutation({
    ...undoAutoRuleMutation(),
    onSuccess: (data) =>
      toast.onSuccess(
        t("auto.placeholdersDone", { verdicts: data.reverted_verdicts, rows: data.unmarked_rows }),
      ),
    onError: toast.onError,
  });
  const rescue = useMutation({
    ...revertRescueFilledMutation(),
    onSuccess: (data) => toast.onSuccess(t("auto.rescueDone", { value: data.reopened })),
    onError: toast.onError,
  });

  return (
    <Menu position="bottom-end">
      <Menu.Target>
        <Button
          size="sm"
          variant="default"
          rightSection={<IconChevronDown size={14} />}
          loading={placeholders.isPending || rescue.isPending}
        >
          {t("auto.title")}
        </Button>
      </Menu.Target>
      <Menu.Dropdown>
        <Menu.Label>{t("auto.placeholders")}</Menu.Label>
        {RULES.map((rule) => (
          <Menu.Item
            key={rule}
            onClick={async () => {
              // 撤销只动此刻数到的这一批.
              const listed = await previewAutoRuleUndo({
                query: { rule },
                throwOnError: true,
              }).catch((error: unknown) => void toast.onError(error));
              if (!listed?.data) return;
              const { verdicts, rows, seen } = listed.data;
              const title = t("auto.placeholdersTitle", { rule: t(`auto.rules.${rule}`) });
              const label = t("auto.placeholdersAction");
              const body = `${t("auto.placeholdersConfirm")} ${t("auto.placeholdersCount", { verdicts, rows })}`;
              if (await ask(title, body, label)) {
                placeholders.mutate({ body: { rule, seen } });
              }
            }}
          >
            {t(`auto.rules.${rule}`)}
          </Menu.Item>
        ))}
        <Menu.Divider />
        <Menu.Item
          onClick={async () => {
            const listed = await listRescueFilled({ throwOnError: true }).catch(
              (error: unknown) => void toast.onError(error),
            );
            if (!listed?.data) return;
            const { count, seen } = listed.data;
            const body = `${t("auto.rescueConfirm")} ${t("auto.rescueCount", { value: count })}`;
            if (await ask(t("auto.rescue"), body, t("restore"))) {
              rescue.mutate({ body: { seen } });
            }
          }}
        >
          {t("auto.rescue")}
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

export function RevertWithdrawButton({ batchId }: { batchId: string }) {
  const { t } = useTranslation("undo");
  const toast = useRevertToast();
  const revert = useMutation({
    ...revertWithdrawBatchMutation(),
    onSuccess: (data) =>
      toast.onSuccess(
        t("auto.withdrawDone", { value: data.reverted, skipped: data.skipped?.length ?? 0 }),
      ),
    onError: toast.onError,
  });
  return (
    <Group>
      <Button
        size="compact-sm"
        variant="light"
        loading={revert.isPending}
        onClick={async () => {
          if (await ask(t("auto.withdraw"), t("auto.withdrawConfirm"), t("restore"))) {
            revert.mutate({ path: { batch_id: batchId } });
          }
        }}
      >
        {t("auto.withdraw")}
      </Button>
    </Group>
  );
}
