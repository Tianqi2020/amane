// (fork) 云下载存到 115 的哪个文件夹: 改路径, 并问原来文件夹里的要不要在 115 上一起搬过去.
import { Checkbox, Stack, Text, TextInput } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115JobsCloudLeftBehindOptions,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import { FormModal } from "@/components/common/form-modal";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { formatFileSize } from "@/lib/utils";
import { useRefreshCloud115 } from "./use-cloud115";
import { useTransferActions } from "./use-transfers";

export function CloudFolderModal({ folder, onClose }: { folder: string; onClose: () => void }) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const { moveCloud } = useTransferActions();
  const [typed, setTyped] = useState(folder);
  const [together, setTogether] = useState(true);
  const next = typed.trim();
  const [asked] = useDebouncedValue(next, 300);
  const left = useQuery({
    ...cloud115JobsCloudLeftBehindOptions({ query: { folder: asked } }),
    enabled: asked !== "" && asked !== folder,
  });
  const staying = asked === next && next !== folder ? left.data : undefined;
  const save = useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    onSuccess: () => {
      if (together && staying !== undefined && staying.films > 0)
        moveCloud.mutate({ body: { seen: staying.seen ?? "" } });
      refresh();
      onClose();
    },
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("cloudFolder.title")}
      size="simple"
      submitting={save.isPending}
      submitDisabled={next === "" || next === folder || asked !== next || left.isFetching}
      onSubmit={() => save.mutate({ body: { cloud115: { cloud_folder: next } } })}
    >
      <Stack gap="md">
        <TextInput
          label={t("cloudFolder.label")}
          description={t("cloudFolder.hint")}
          value={typed}
          onChange={(event) => setTyped(event.currentTarget.value)}
          data-autofocus
        />
        {staying !== undefined && staying.films > 0 && (
          <Stack gap={4}>
            <Checkbox
              label={t("cloudFolder.together", {
                count: staying.films,
                size: formatFileSize(staying.size),
              })}
              checked={together}
              onChange={(event) => setTogether(event.currentTarget.checked)}
            />
            <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
              {t("cloudFolder.from", { places: staying.places.join(", ") })}
            </Text>
          </Stack>
        )}
      </Stack>
    </FormModal>
  );
}
