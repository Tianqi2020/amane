// (fork) 弃置原因表单: 预设原因、自定义原因、备注. 单部与批量弃置共用.
import { Chip, Group, TagsInput, Text, Textarea } from "@mantine/core";
import { useTranslation } from "react-i18next";

export function DiscardReasonFields({
  reasonsLabel,
  commentLabel,
  presets,
  chosen,
  onChosenChange,
  custom,
  onCustomChange,
  comment,
  onCommentChange,
}: {
  reasonsLabel: string;
  commentLabel: string;
  presets: readonly string[];
  chosen: string[];
  onChosenChange: (value: string[]) => void;
  custom: string[];
  onCustomChange: (value: string[]) => void;
  comment: string;
  onCommentChange: (value: string) => void;
}) {
  const { t } = useTranslation("metadata");
  return (
    <>
      <div>
        <Text size="sm" fw={500} mb={6}>
          {reasonsLabel}
        </Text>
        <Chip.Group multiple value={chosen} onChange={onChosenChange}>
          <Group gap={6}>
            {presets.map((reason) => (
              <Chip key={reason} value={reason} size="xs">
                {reason}
              </Chip>
            ))}
          </Group>
        </Chip.Group>
      </div>
      <TagsInput
        label={t("discard.customReasons")}
        description={t("discard.customReasonsHint")}
        value={custom}
        onChange={onCustomChange}
      />
      <Textarea
        label={commentLabel}
        value={comment}
        onChange={(event) => onCommentChange(event.currentTarget.value)}
        autosize
        minRows={2}
        maxRows={6}
      />
    </>
  );
}
