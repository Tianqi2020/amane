// (fork) 影片详情页头的「更多」: 字段锁定、对比来源、弃置、删除. 常用的刮削与编辑留在外面.
import { Button, Menu } from "@mantine/core";
import {
  IconArchive,
  IconCheck,
  IconChevronDown,
  IconGitMerge,
  IconHistory,
  IconLock,
  IconLockOpen,
  IconStack2,
  IconTrash,
} from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { MetadataField } from "@/client/types.gen";
import { FIELD_LABEL_KEY, LOCKABLE_FIELDS } from "@/lib/media/metadata-fields";
import { toneColor } from "@/lib/ui-colors";

export function FilmMoreMenu({
  busy,
  lockedFields,
  onToggleLock,
  onLockAll,
  onMerge,
  onAddSource,
  onHistory,
  onDiscard,
  canDiscard,
  onDelete,
}: {
  busy: boolean;
  lockedFields: ReadonlySet<MetadataField>;
  onToggleLock: (field: MetadataField) => void;
  onLockAll: (locked: boolean) => void;
  onMerge: () => void;
  /** 手动记下这部片收录了哪一部 (合集识别). */
  onAddSource: () => void;
  onHistory: () => void;
  /** 已弃置的不出这一项. */
  onDiscard: (() => void) | null;
  canDiscard: boolean;
  onDelete: () => void;
}) {
  const { t } = useTranslation(["metadata", "common", "undo"]);
  const allLocked = LOCKABLE_FIELDS.every((field) => lockedFields.has(field));
  return (
    <Menu shadow="md" position="bottom-end" width={220}>
      <Menu.Target>
        <Button
          size="sm"
          variant="default"
          rightSection={<IconChevronDown size={14} />}
          loading={busy}
        >
          {t("detailTabs.more")}
        </Button>
      </Menu.Target>
      <Menu.Dropdown>
        <Menu.Sub>
          <Menu.Sub.Target>
            <Menu.Sub.Item leftSection={<IconLock size={14} />}>{t("lock.manage")}</Menu.Sub.Item>
          </Menu.Sub.Target>
          <Menu.Sub.Dropdown mah="70vh" style={{ overflowY: "auto" }}>
            <Menu.Item onClick={() => onLockAll(!allLocked)}>
              {allLocked ? t("lock.clearAll") : t("lock.all")}
            </Menu.Item>
            <Menu.Divider />
            {LOCKABLE_FIELDS.map((field) => (
              <Menu.Item
                key={field}
                closeMenuOnClick={false}
                onClick={() => onToggleLock(field)}
                leftSection={
                  lockedFields.has(field) ? <IconLock size={14} /> : <IconLockOpen size={14} />
                }
                rightSection={lockedFields.has(field) ? <IconCheck size={14} /> : undefined}
              >
                {t(FIELD_LABEL_KEY[field])}
              </Menu.Item>
            ))}
          </Menu.Sub.Dropdown>
        </Menu.Sub>
        <Menu.Item leftSection={<IconGitMerge size={14} />} onClick={onMerge}>
          {t("merge.title")}
        </Menu.Item>
        <Menu.Item leftSection={<IconStack2 size={14} />} onClick={onAddSource}>
          {t("compilation.add.menu")}
        </Menu.Item>
        <Menu.Item leftSection={<IconHistory size={14} />} onClick={onHistory}>
          {t("undo:title")}
        </Menu.Item>
        <Menu.Divider />
        {onDiscard !== null && (
          <Menu.Item
            leftSection={<IconArchive size={14} />}
            disabled={!canDiscard}
            onClick={onDiscard}
          >
            {t("discard.action")}
          </Menu.Item>
        )}
        <Menu.Item
          color={toneColor("danger")}
          leftSection={<IconTrash size={14} />}
          onClick={onDelete}
        >
          {t("common:actions.delete")}
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}
