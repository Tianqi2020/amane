import {
  Button,
  Checkbox,
  FileButton,
  Group,
  PasswordInput,
  Stack,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  importDiscardKeysMutation,
  listDiscardKeyPacksOptions,
  retireDiscardKeyPacksMutation,
} from "@/client/@tanstack/react-query.gen";
import { confirmDiscardKeysSaved, exportDiscardKeys } from "@/client/sdk.gen";
import { confirm } from "@/lib/confirm";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";

function useErrorToast() {
  const { t } = useTranslation("common");
  return (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("toast.operationFailed")),
      color: "red",
      autoClose: false,
    });
}

/** 退役: 用户确认 115 上已经删掉的包, 之后它们不再占着钥匙. */
export function RetirePacksModal({ keyId, onClose }: { keyId: string; onClose: () => void }) {
  const { t } = useTranslation("settings");
  const queryClient = useQueryClient();
  const onError = useErrorToast();
  const [chosen, setChosen] = useState<number[]>([]);
  const [count, setCount] = useState("");
  const { data } = useQuery(listDiscardKeyPacksOptions({ path: { key_id: keyId } }));
  const packs = (data?.items ?? []).filter((p) => !p.retired_at && p.state !== "writing");
  const mutation = useMutation({
    ...retireDiscardKeyPacksMutation(),
    onSuccess: () => {
      void queryClient.invalidateQueries();
      onClose();
    },
    onError,
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("discardKeys.retire.title")}
      size="form"
      submitting={mutation.isPending}
      submitColor="red"
      submitLabel={t("discardKeys.retire.submit")}
      cancelLabel={t("discardKeys.cancel")}
      submitDisabled={chosen.length === 0 || Number(count) !== chosen.length}
      onSubmit={() =>
        mutation.mutate({
          path: { key_id: keyId },
          body: { pack_ids: chosen, confirm: chosen.length },
        })
      }
    >
      <Stack gap="xs">
        <Text size="sm">{t("discardKeys.retire.warning")}</Text>
        <Checkbox
          label={t("discardKeys.retire.all")}
          checked={packs.length > 0 && chosen.length === packs.length}
          onChange={(event) => setChosen(event.currentTarget.checked ? packs.map((p) => p.id) : [])}
        />
        {packs.map((pack) => (
          <Checkbox
            key={pack.id}
            label={`${pack.number} · ${pack.kind} · ${pack.path} · ${new Date(pack.written_at).toLocaleString()}`}
            description={
              pack.remote_path
                ? t("discardKeys.retire.uploaded", { path: pack.remote_path })
                : undefined
            }
            error={
              pack.state === "restore_pending" ? t("discardKeys.retire.restorePending") : undefined
            }
            checked={chosen.includes(pack.id)}
            onChange={(event) =>
              setChosen(
                event.currentTarget.checked
                  ? [...chosen, pack.id]
                  : chosen.filter((id) => id !== pack.id),
              )
            }
          />
        ))}
        <TextInput
          label={t("discardKeys.retire.confirm", { total: chosen.length })}
          value={count}
          onChange={(event) => setCount(event.currentTarget.value)}
        />
      </Stack>
    </FormModal>
  );
}

/** 主密钥输入: 粘贴或选文件; 只放在组件状态里, 不保存. */
function MasterKeyInput({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const { t } = useTranslation("settings");
  const readFailed = useReadFailed();
  return (
    <Stack gap={4}>
      <Group align="flex-end" gap="xs" wrap="nowrap">
        <PasswordInput
          style={{ flex: 1 }}
          label={t("discardKeys.master.label")}
          autoComplete="off"
          value={value}
          onChange={(event) => onChange(event.currentTarget.value)}
        />
        <FileButton
          onChange={(file) => void file?.text().then((text) => onChange(text.trim()), readFailed)}
        >
          {(props) => (
            <Button variant="default" {...props}>
              {t("discardKeys.master.file")}
            </Button>
          )}
        </FileButton>
      </Group>
      <Text size="xs" c="dimmed">
        {t("discardKeys.master.note")}
      </Text>
    </Stack>
  );
}

export function ExportKeysModal({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation("settings");
  const onError = useErrorToast();
  const [master, setMaster] = useState("");
  const mutation = useMutation({
    mutationFn: async () => {
      const { data, response } = await exportDiscardKeys({
        body: { master_key: master },
        parseAs: "blob",
        throwOnError: true,
      });
      const disposition = response?.headers.get("content-disposition") ?? "";
      const link = document.createElement("a");
      link.href = URL.createObjectURL(data as Blob);
      link.download = /filename="([^"]+)"/.exec(disposition)?.[1] ?? "amane-discard-keys.rar";
      link.click();
      URL.revokeObjectURL(link.href);
      // (fork) 「另存为」可能被取消: 用户确认存好了才记为已导出 (之后会删 115 上的原件)
      const saved = await confirm({
        title: t("discardKeys.saved.title"),
        message: t("discardKeys.saved.body"),
        confirmLabel: t("discardKeys.saved.confirm"),
      });
      const ids = response?.headers.get("x-amane-key-ids")?.split(",").filter(Boolean) ?? [];
      if (saved) await confirmDiscardKeysSaved({ body: { key_ids: ids }, throwOnError: true });
    },
    onSuccess: onClose,
    onError,
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("discardKeys.export")}
      size="simple"
      stickyFooter={false}
      submitting={mutation.isPending}
      submitLabel={t("discardKeys.export")}
      cancelLabel={t("discardKeys.cancel")}
      submitDisabled={master.trim() === ""}
      onSubmit={() => mutation.mutate()}
    >
      <MasterKeyInput value={master} onChange={setMaster} />
    </FormModal>
  );
}

/** (fork) 读本地文件失败的提示. */
function useReadFailed() {
  const { t } = useTranslation("settings");
  return (err: unknown) =>
    notifications.show({
      message: t("discardKeys.readFailed", {
        reason: extractErrorMessage(err, t("discardKeys.readFailedUnknown")),
      }),
      color: "red",
    });
}

function toBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => resolve(String(reader.result).split(",")[1] ?? ""));
    reader.addEventListener("error", () => reject(reader.error));
    reader.readAsDataURL(file);
  });
}

export function ImportKeysModal({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation("settings");
  const queryClient = useQueryClient();
  const onError = useErrorToast();
  const readFailed = useReadFailed();
  const [master, setMaster] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const mutation = useMutation({
    ...importDiscardKeysMutation(),
    onSuccess: (result) => {
      notifications.show({
        message: t("discardKeys.imported", {
          keys: result.keys_added,
          packs: result.packs_added,
        }),
        color: "teal",
      });
      void queryClient.invalidateQueries();
      onClose();
    },
    onError,
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("discardKeys.import")}
      size="simple"
      stickyFooter={false}
      submitting={mutation.isPending}
      submitLabel={t("discardKeys.import")}
      cancelLabel={t("discardKeys.cancel")}
      submitDisabled={master.trim() === "" || file === null}
      onSubmit={() => {
        if (file) {
          void toBase64(file).then(
            (encoded) => mutation.mutate({ body: { master_key: master, file_base64: encoded } }),
            readFailed,
          );
        }
      }}
    >
      <Stack gap="sm">
        <FileButton accept=".rar" onChange={setFile}>
          {(props) => (
            <Button variant="default" {...props}>
              {file?.name ?? t("discardKeys.importFile")}
            </Button>
          )}
        </FileButton>
        <MasterKeyInput value={master} onChange={setMaster} />
      </Stack>
    </FormModal>
  );
}
