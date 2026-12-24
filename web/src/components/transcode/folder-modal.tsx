// (fork) 选转好的影片、换下来的旧文件放在本机哪个文件夹. 与设置里的同名项是同一个值.
import { Alert, Button, Group, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { getConfigQueryKey, updateConfigMutation } from "@/client/@tanstack/react-query.gen";
import { FormModal } from "@/components/common/form-modal";
import { PathPicker } from "@/components/path-picker";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { toneColor } from "@/lib/ui-colors";
import { useRefreshTranscode } from "./use-transcode";

export type TranscodeFolder = "output_folder" | "replaced_folder";

export function TranscodeFolderModal({
  which,
  folder,
  onClose,
}: {
  which: TranscodeFolder;
  folder: string;
  onClose: () => void;
}) {
  const { t } = useTranslation("transcode");
  const refresh = useRefreshTranscode();
  const [chosen, setChosen] = useState(folder);
  const next = chosen.trim();
  const save = useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    onSuccess: () => {
      refresh();
      onClose();
    },
  });
  return (
    <FormModal
      opened
      onClose={onClose}
      title={t(`folder.${which}.title`)}
      size="simple"
      submitting={save.isPending}
      submitDisabled={next === "" || next === folder}
      onSubmit={() =>
        save.mutate({
          body: {
            transcode:
              which === "output_folder" ? { output_folder: next } : { replaced_folder: next },
          },
        })
      }
    >
      <PathPicker
        label={t("folder.label")}
        description={t(`folder.${which}.hint`)}
        value={chosen}
        onChange={setChosen}
        initialPath={folder || undefined}
        pathType="directory"
      />
    </FormModal>
  );
}

/** 没选文件夹就做不了这一页的事时, 提醒并当场选. */
export function FolderNeeded({ which }: { which: TranscodeFolder }) {
  const { t } = useTranslation("transcode");
  const [choosing, setChoosing] = useState(false);
  return (
    <Alert color={toneColor("warning")} variant="light" style={{ flexShrink: 0 }}>
      <Group gap="sm">
        <Text size="sm">{t(`folder.${which}.unset`)}</Text>
        <Button size="xs" onClick={() => setChoosing(true)}>
          {t("folder.choose")}
        </Button>
      </Group>
      {choosing && (
        <TranscodeFolderModal which={which} folder="" onClose={() => setChoosing(false)} />
      )}
    </Alert>
  );
}
