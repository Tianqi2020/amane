/** (fork) 还原 NFO 前选版本: 上一版或最早那份, 各写明是哪天的备份. */
import { Center, Loader, Radio, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { batchNfoBackups } from "@/client/sdk.gen";
import type { NfoBackupDates, NfoVersion } from "@/client/types.gen";
import { FormModal } from "@/components/common/form-modal";
import { useResettingState } from "@/hooks/use-resetting-state";
import { extractErrorMessage } from "@/lib/api-error";

interface RestoreNfoDialogProps {
  mediaFileIds: number[];
  opened: boolean;
  onClose: () => void;
  onConfirm: (version: NfoVersion) => void;
}

export function RestoreNfoDialog({
  mediaFileIds,
  opened,
  onClose,
  onConfirm,
}: RestoreNfoDialogProps) {
  const { t } = useTranslation(["library", "common"]);
  const [version, setVersion] = useResettingState<NfoVersion>(() => "previous", opened);
  const preview = useQuery({
    queryKey: ["nfo-backups", mediaFileIds.join(",")],
    queryFn: async () => {
      const { data } = await batchNfoBackups({
        body: { ids: mediaFileIds },
        throwOnError: true,
      });
      return data;
    },
    enabled: opened && mediaFileIds.length > 0,
    gcTime: 0,
  });

  function describe(dates: NfoBackupDates | undefined): string {
    if (!dates?.earliest || !dates.latest) return t("actions.restoreNfoNone");
    const first = new Date(dates.earliest).toLocaleDateString();
    const last = new Date(dates.latest).toLocaleDateString();
    return first === last
      ? t("actions.restoreNfoDay", { num: dates.files, day: first })
      : t("actions.restoreNfoDays", { num: dates.files, first, last });
  }

  const chosen = preview.data?.[version];

  return (
    <FormModal
      opened={opened}
      onClose={onClose}
      title={t("actions.restoreNfoTitle")}
      size="simple"
      onSubmit={() => onConfirm(version)}
      // 读取备份期间只挡确认, 取消和关闭照常.
      submitDisabled={preview.isLoading || !chosen?.files}
      submitLabel={t("actions.restoreNfo")}
      error={
        preview.error
          ? extractErrorMessage(preview.error, t("common:toast.operationFailed"))
          : undefined
      }
    >
      <Stack gap="md">
        <Text size="sm">{t("actions.restoreNfoDesc", { num: mediaFileIds.length })}</Text>
        {preview.isLoading ? (
          <Center>
            <Loader size="sm" />
          </Center>
        ) : null}
        <Radio.Group value={version} onChange={(value) => setVersion(value as NfoVersion)}>
          <Stack gap="xs">
            <Radio
              value="previous"
              label={t("actions.restoreNfoPrevious")}
              description={preview.isLoading ? undefined : describe(preview.data?.previous)}
            />
            <Radio
              value="original"
              label={t("actions.restoreNfoOriginal")}
              description={preview.isLoading ? undefined : describe(preview.data?.original)}
            />
          </Stack>
        </Radio.Group>
      </Stack>
    </FormModal>
  );
}
