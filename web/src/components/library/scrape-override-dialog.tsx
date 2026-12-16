import { Input, TextInput } from "@mantine/core";
import { useTranslation } from "react-i18next";
import type { ContentType, MediaFileResponse } from "@/client/types.gen";
import { EnumToggle } from "@/components/common/enum-toggle";
import { FormModal } from "@/components/common/form-modal";
import { useResettingState } from "@/hooks/use-resetting-state";
import { CONTENT_TYPES } from "@/lib/exhaustive-maps";

const CONTENT_TYPE_OPTIONS = ["", ...CONTENT_TYPES] as const;

type ContentTypeChoice = (typeof CONTENT_TYPE_OPTIONS)[number];

interface ScrapeOverrideDialogProps {
  target: MediaFileResponse | null;
  saving: boolean;
  onClose: () => void;
  onSubmit: (number: string, contentType: ContentType | undefined) => void;
}

export function ScrapeOverrideDialog({
  target,
  saving,
  onClose,
  onSubmit,
}: ScrapeOverrideDialogProps) {
  const { t } = useTranslation(["library", "common"]);

  // 换目标 / 关闭时复位表单 (原先靠子组件按目标 id 重新挂载).
  const resetKey = target?.id ?? null;
  const [number, setNumber] = useResettingState(() => target?.number ?? "", resetKey);
  const [contentType, setContentType] = useResettingState<ContentTypeChoice>(() => "", resetKey);
  const trimmed = number.trim();

  return (
    <FormModal
      opened={target != null}
      onClose={onClose}
      title={t("scrapeOverride.title")}
      size="simple"
      submitting={saving}
      submitDisabled={trimmed === ""}
      submitLabel={t("scrapeOverride.submit")}
      onSubmit={() => onSubmit(trimmed, contentType === "" ? undefined : contentType)}
    >
      <TextInput
        label={t("scrapeOverride.number")}
        placeholder={t("scrapeOverride.numberPlaceholder")}
        value={number}
        onChange={(event) => setNumber(event.currentTarget.value)}
        data-autofocus
      />
      <Input.Wrapper
        label={t("scrapeOverride.contentType")}
        description={t("scrapeOverride.contentTypeHint")}
      >
        <EnumToggle
          fullWidth
          options={CONTENT_TYPE_OPTIONS}
          value={contentType}
          onChange={setContentType}
          getLabel={(value) =>
            value === ""
              ? t("scrapeOverride.contentTypeAuto")
              : t(`scrapeOverride.contentTypes.${value}`)
          }
        />
      </Input.Wrapper>
    </FormModal>
  );
}
