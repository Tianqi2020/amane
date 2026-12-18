import { Button, Group, Input, Modal, Stack } from "@mantine/core";
import { IconFolderPlus, IconTrash } from "@tabler/icons-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { FileBrowser, PathPicker } from "@/components/path-picker";

interface ExtraPathsInputProps {
  value: string[];
  onChange: (value: string[]) => void;
  /** 弹窗打开时的起点: 一般是主文件夹. */
  initialPath?: string;
}

/**
 * (fork) 媒体库的额外文件夹: 里面的片同样归本库、要扫描和监控; 整理时落到去向库, 没设去向时落到主文件夹.
 * 「添加文件夹」弹窗可以一次多选.
 */
export function ExtraPathsInput({ value, onChange, initialPath }: ExtraPathsInputProps) {
  const { t } = useTranslation("library");
  const { t: tc } = useTranslation("common");
  const [browsing, setBrowsing] = useState(false);

  const setAt = (index: number, path: string) =>
    onChange(value.map((p, i) => (i === index ? path : p)));
  const removeAt = (index: number) => onChange(value.filter((_, i) => i !== index));
  const append = (paths: string[]) => {
    const known = new Set(value.map((p) => p.trim()));
    onChange([...value, ...paths.filter((p) => p.trim() && !known.has(p.trim()))]);
  };

  return (
    <Input.Wrapper label={t("extraPaths.label")} description={t("extraPaths.hint")}>
      <Stack gap="xs" mt={6}>
        {value.map((path, index) => (
          <Group key={index} gap="xs" wrap="nowrap" align="flex-end">
            <div style={{ flex: 1 }}>
              <PathPicker
                value={path}
                onChange={(next) => setAt(index, next)}
                pathType="directory"
                initialPath={initialPath}
                placeholder={t("placeholder")}
              />
            </div>
            <HintedActionIcon
              label={t("extraPaths.remove")}
              variant="subtle"
              color="red"
              size="lg"
              onClick={() => removeAt(index)}
            >
              <IconTrash size={16} />
            </HintedActionIcon>
          </Group>
        ))}
        <Group>
          <Button
            type="button"
            variant="light"
            size="xs"
            leftSection={<IconFolderPlus size={16} />}
            onClick={() => setBrowsing(true)}
          >
            {t("extraPaths.add")}
          </Button>
        </Group>
      </Stack>
      <Modal
        opened={browsing}
        onClose={() => setBrowsing(false)}
        title={t("extraPaths.dialogTitle")}
        size="90vw"
        styles={{ content: { maxWidth: 1280 } }}
        centered
      >
        <FileBrowser
          initialPath={initialPath || "."}
          selectionType="directory"
          allowMultiple
          showPathInput
          onSelect={(paths) => {
            append(paths);
            setBrowsing(false);
          }}
        />
        <Group justify="flex-end" mt="md">
          <Button variant="subtle" size="sm" onClick={() => setBrowsing(false)}>
            {tc("actions.cancel")}
          </Button>
        </Group>
      </Modal>
    </Input.Wrapper>
  );
}
