// (fork) 「暂停处理」: 详情页提示条与解除、手动加标记、清单导入失败提示.
import { Alert, Button, Group, Select, Stack, Text, Textarea } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconPlayerPause } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  addProcessingHoldsMutation,
  listProcessingHoldsOptions,
  releaseProcessingHoldMutation,
} from "@/client/@tanstack/react-query.gen";
import type { HoldReason } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";

const HOLD_REASONS: HoldReason[] = ["age_unverified", "other"];

function useHoldFeedback() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  return {
    refresh: () => void queryClient.invalidateQueries(),
    onError: (error: unknown) =>
      notifications.show({
        message: extractErrorMessage(error, t("common:toast.operationFailed")),
        color: notificationColor("error"),
      }),
  };
}

/** 详情页: 暂停中显示提示条与「解除」, 否则显示「暂停处理」按钮. */
export function ProcessingHoldNotice({ number, held }: { number: string; held: boolean }) {
  const { t } = useTranslation("metadata");
  const { refresh, onError } = useHoldFeedback();
  const [opened, setOpened] = useState<"release" | "add" | null>(null);
  const [text, setText] = useState("");
  const [reason, setReason] = useState<HoldReason>("age_unverified");
  const holds = useQuery({ ...listProcessingHoldsOptions({ query: { number } }), enabled: held });
  const current = holds.data?.items[0];
  const close = () => {
    setOpened(null);
    setText("");
  };
  const done = () => {
    close();
    refresh();
  };
  const release = useMutation({ ...releaseProcessingHoldMutation(), onSuccess: done, onError });
  const add = useMutation({ ...addProcessingHoldsMutation(), onSuccess: done, onError });

  return (
    <>
      {held ? (
        <Alert color="yellow" icon={<IconPlayerPause size={18} />} title={t("hold.title")}>
          <Group justify="space-between" align="flex-end" gap="sm">
            <Stack gap={2}>
              {current && <Text size="sm">{t(`hold.reasons.${current.reason}`)}</Text>}
              {current?.note && <Text size="sm">{current.note}</Text>}
              <Text size="xs" c="dimmed">
                {t("hold.effect")}
              </Text>
            </Stack>
            <Button
              size="xs"
              variant="default"
              disabled={!current}
              onClick={() => setOpened("release")}
            >
              {t("hold.release")}
            </Button>
          </Group>
        </Alert>
      ) : (
        <Group>
          <Button
            size="compact-sm"
            variant="default"
            leftSection={<IconPlayerPause size={14} />}
            onClick={() => setOpened("add")}
          >
            {t("hold.add")}
          </Button>
        </Group>
      )}
      <FormModal
        opened={opened !== null}
        onClose={close}
        title={opened === "release" ? t("hold.releaseTitle") : t("hold.add")}
        submitLabel={opened === "release" ? t("hold.release") : t("hold.add")}
        submitting={release.isPending || add.isPending}
        submitDisabled={opened === "release" && !text.trim()}
        onSubmit={() => {
          if (opened === "release" && current) {
            release.mutate({ path: { hold_id: current.id }, body: { basis: text.trim() } });
          } else if (opened === "add") {
            add.mutate({ body: { numbers: [number], reason, note: text.trim() || null } });
          }
        }}
      >
        <Stack gap="sm">
          {opened === "add" && (
            <Select
              label={t("hold.reason")}
              data={HOLD_REASONS.map((value) => ({ value, label: t(`hold.reasons.${value}`) }))}
              value={reason}
              onChange={(value) => value && setReason(value as HoldReason)}
              allowDeselect={false}
            />
          )}
          <Textarea
            label={opened === "release" ? t("hold.basis") : t("hold.note")}
            required={opened === "release"}
            autosize
            minRows={2}
            value={text}
            onChange={(event) => setText(event.currentTarget.value)}
          />
        </Stack>
      </FormModal>
    </>
  );
}

/** 片库页顶部: 启动时清单文件没能导入. */
export function ProcessingHoldImportError() {
  const { t } = useTranslation("metadata");
  const holds = useQuery(listProcessingHoldsOptions());
  const error = holds.data?.import_error;
  if (!error) return null;
  return (
    <Alert color="red" title={t("hold.importError")}>
      {error}
    </Alert>
  );
}
