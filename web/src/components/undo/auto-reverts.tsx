/** (fork) 程序自动处理的整批撤销: 自动占位图裁决、兜底失败行自动结案、一次刮削撤回的演员别名与字段. */

import { Button, Group, Menu, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import {
  revertRescueFilledMutation,
  revertWithdrawBatchMutation,
  undoAutoRuleMutation,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

const RULES = ["calibrated", "same_as_other_site", "shared_url"] as const;

function useRevertToast() {
  const { t } = useTranslation("undo");
  const queryClient = useQueryClient();
  return {
    onSuccess: (message: string) => {
      notifications.show({ message, color: "teal" });
      void queryClient.invalidateQueries();
    },
    onError: (error: unknown) =>
      notifications.show({ message: extractErrorMessage(error, t("failed")), color: "red" }),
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
    <Group gap="sm" wrap="wrap">
      <Text size="sm" c="dimmed">
        {t("auto.title")}
      </Text>
      <Menu>
        <Menu.Target>
          <Button size="sm" variant="default" loading={placeholders.isPending}>
            {t("auto.placeholders")}
          </Button>
        </Menu.Target>
        <Menu.Dropdown>
          {RULES.map((rule) => (
            <Menu.Item
              key={rule}
              onClick={async () => {
                const label = t(`auto.rules.${rule}`);
                if (await ask(label, t("auto.placeholdersConfirm"), t("toast.undo"))) {
                  placeholders.mutate({ body: { rule } });
                }
              }}
            >
              {t(`auto.rules.${rule}`)}
            </Menu.Item>
          ))}
        </Menu.Dropdown>
      </Menu>
      <Button
        size="sm"
        variant="default"
        loading={rescue.isPending}
        onClick={async () => {
          if (await ask(t("auto.rescue"), t("auto.rescueConfirm"), t("toast.undo"))) {
            rescue.mutate({});
          }
        }}
      >
        {t("auto.rescue")}
      </Button>
    </Group>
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
          if (await ask(t("auto.withdraw"), t("auto.withdrawConfirm"), t("toast.undo"))) {
            revert.mutate({ path: { batch_id: batchId } });
          }
        }}
      >
        {t("auto.withdraw")}
      </Button>
    </Group>
  );
}
