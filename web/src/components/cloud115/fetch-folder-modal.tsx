// (fork) 取回的影片放在本机哪里: 选文件夹, 并问原来文件夹里还没入库的要不要一起搬过去.
import { Checkbox, Stack, Text } from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import {
  cloud115JobsLeftBehindOptions,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import { FormModal } from "@/components/common/form-modal";
import { PathPicker } from "@/components/path-picker";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { formatFileSize } from "@/lib/utils";
import { useRefreshCloud115 } from "./use-cloud115";
import { useTransferActions } from "./use-transfers";

export function FetchFolderModal({
  folder,
  zIndex,
  onClose,
}: {
  folder: string;
  zIndex?: number;
  onClose: () => void;
}) {
  const { t } = useTranslation("cloud115");
  const refresh = useRefreshCloud115();
  const { relocate } = useTransferActions();
  const [chosen, setChosen] = useState(folder);
  const [together, setTogether] = useState(true);
  const next = chosen.trim();
  const [asked] = useDebouncedValue(next, 300);
  const left = useQuery({
    ...cloud115JobsLeftBehindOptions({ query: { folder: asked } }),
    enabled: asked !== "" && asked !== folder,
  });
  const staying = asked === next && next !== folder ? left.data : undefined;
  const save = useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    onSuccess: () => {
      if (together && staying !== undefined && staying.films > 0)
        relocate.mutate({ body: { seen: staying.seen ?? "" } });
      refresh();
      onClose();
    },
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t("fetchFolder.title")}
      size="simple"
      zIndex={zIndex}
      submitting={save.isPending}
      submitDisabled={next === "" || next === folder || asked !== next || left.isFetching}
      onSubmit={() => save.mutate({ body: { cloud115: { fetch_folder: next } } })}
    >
      <Stack gap="md">
        <PathPicker
          label={t("fetchFolder.label")}
          description={t("fetchFolder.hint")}
          value={chosen}
          onChange={setChosen}
          initialPath={folder || undefined}
          pathType="directory"
        />
        {staying !== undefined && staying.films > 0 && (
          <Stack gap={4}>
            <Checkbox
              label={t("fetchFolder.together", {
                count: staying.films,
                size: formatFileSize(staying.size),
              })}
              checked={together}
              onChange={(event) => setTogether(event.currentTarget.checked)}
            />
            <Text size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>
              {t("fetchFolder.from", { places: staying.places.join(", ") })}
            </Text>
          </Stack>
        )}
      </Stack>
    </FormModal>
  );
}
