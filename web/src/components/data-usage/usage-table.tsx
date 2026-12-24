import { Badge, Button, Checkbox, Group, Table, Text, Tooltip } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { DataUsageItem } from "@/client/types.gen";
import { BackupDetails } from "@/components/data-usage/backup-details"; // (fork)
import { SettingsLink } from "@/components/common/settings-link";
import { SortableTh } from "@/components/common/sortable-th";
import { useUsageLabels } from "@/hooks/use-usage-labels";
import {
  LEVEL_COLOR,
  isSelectable,
  sumBytes,
  type UsageGroup,
  type UsageView,
} from "@/lib/data-usage";
import { sortRows, useLocalSort, type SortAccessors } from "@/lib/table-sort";
import { formatFileSize } from "@/lib/utils";
import { toneColor } from "@/lib/ui-colors";

/** (fork) 有对应设置的条目: 类型 -> 设置分页 id 与直达文案键 (common:settingsLink.*). */
const ITEM_SETTINGS: Partial<Record<DataUsageItem["type"], { section: string; labelKey: string }>> =
  {
    sources: { section: "data", labelKey: "retentionSettings" },
    database_backup: { section: "data", labelKey: "backupSettings" },
    app_logs: { section: "data", labelKey: "logSettings" },
    task_logs: { section: "data", labelKey: "logSettings" },
    library_trash: { section: "cleanup", labelKey: "trashSettings" },
    test_mode: { section: "test_mode", labelKey: "testModeSettings" },
    library_undo: { section: "test_mode", labelKey: "testModeSettings" },
  };

const USAGE_SORT_KEYS = ["name", "path", "size", "files", "level"] as const;
type UsageSortKey = (typeof USAGE_SORT_KEYS)[number];

const NOWRAP = { whiteSpace: "nowrap" } as const;
/** 徽标默认在窄列里被省略号截断; 级别文字必须完整显示. */
const BADGE_STYLES = {
  root: { width: "max-content", maxWidth: "none", overflow: "visible", flexShrink: 0 },
  label: { overflow: "visible", textOverflow: "clip" },
} as const;

interface UsageTableProps {
  groups: UsageGroup[];
  view: UsageView;
  selected: ReadonlySet<string>;
  runningTasks: number;
  onToggleItem: (key: string) => void;
  onToggleGroup: (group: UsageGroup, checked: boolean) => void;
  /** 「来源库」条目旁的第一层历史清理入口. */
  onOpenSourcesPurge: () => void;
}

/** 位置 / 类型两种视角共用的分组表: 组标题可整组勾选, 行内勾选只作用于可清除的项. */
export function UsageTable({
  groups,
  view,
  selected,
  runningTasks,
  onToggleItem,
  onToggleGroup,
  onOpenSourcesPurge,
}: UsageTableProps) {
  const { t } = useTranslation("dataUsage");
  const { t: tc } = useTranslation("common");
  const labels = useUsageLabels();
  const [showBackups, setShowBackups] = useState(false); // (fork)
  // 分组树里按列排序只排组内的条目 (组本身保持原顺序, 组标题行不动); 状态不进地址
  const sort = useLocalSort("data.usage", USAGE_SORT_KEYS);
  const accessors: SortAccessors<DataUsageItem, UsageSortKey> = {
    name: (item) => (view === "location" ? labels.typeName(item.type) : labels.locationName(item)),
    path: (item) => item.path,
    size: (item) => item.size_bytes,
    files: (item) => item.file_count,
    level: (item) => labels.levelName(item.level),
  };

  function groupHead(group: UsageGroup): { title: string; note?: string; sample?: DataUsageItem } {
    const first = group.items[0];
    if (view === "type" && first) {
      return {
        title: labels.typeName(first.type),
        note: labels.typeNote(first.type),
        sample: first,
      };
    }
    const where = group.location;
    if (where) {
      return {
        title: labels.locationName({ location: where.location, location_label: where.label }),
      };
    }
    return { title: group.id };
  }

  function settingsFor(type: DataUsageItem["type"]) {
    const entry = ITEM_SETTINGS[type];
    if (!entry) return null;
    return (
      <SettingsLink
        variant="text"
        section={entry.section}
        label={tc(`settingsLink.${entry.labelKey}` as never)}
      />
    );
  }

  function disabledReason(item: DataUsageItem): string | null {
    if (item.error) return t("item.error", { error: item.error });
    if (!item.clearable) return t("item.notClearable");
    if (item.needs_idle_worker === true && runningTasks > 0) return t("item.needsIdle");
    return null;
  }

  return (
    <Table.ScrollContainer minWidth={860} type="native">
      <Table verticalSpacing="xs" highlightOnHover>
        <Table.Thead>
          <Table.Tr>
            <Table.Th w={40} />
            <SortableTh field="name" label={t("columns.name")} {...sort} />
            <SortableTh field="path" label={t("columns.path")} {...sort} />
            <SortableTh field="size" label={t("columns.size")} ta="right" {...sort} />
            <SortableTh field="files" label={t("columns.files")} ta="right" {...sort} />
            <SortableTh field="level" label={t("columns.level")} {...sort} />
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {groups.map((group) => {
            const selectable = group.items.filter((item) => isSelectable(item, runningTasks));
            const picked = selectable.filter((item) => selected.has(item.key)).length;
            const head = groupHead(group);
            return [
              <Table.Tr key={`g:${group.id}`} bg="var(--mantine-color-default-hover)">
                <Table.Td>
                  <Checkbox
                    aria-label={t("group.selectAll")}
                    checked={selectable.length > 0 && picked === selectable.length}
                    indeterminate={picked > 0 && picked < selectable.length}
                    disabled={selectable.length === 0}
                    onChange={(event) => onToggleGroup(group, event.currentTarget.checked)}
                  />
                </Table.Td>
                <Table.Td colSpan={2}>
                  <Text fw={600} size="sm">
                    {head.title}
                  </Text>
                  {head.note ? (
                    <Text size="xs" c="dimmed">
                      {head.note}
                    </Text>
                  ) : null}
                </Table.Td>
                <Table.Td ta="right" style={NOWRAP}>
                  <Text fw={600} size="sm">
                    {formatFileSize(sumBytes(group.items))}
                  </Text>
                </Table.Td>
                <Table.Td />
                <Table.Td style={NOWRAP}>
                  {head.sample ? (
                    <Badge
                      color={LEVEL_COLOR[head.sample.level]}
                      variant="light"
                      styles={BADGE_STYLES}
                    >
                      {labels.levelName(head.sample.level)}
                    </Badge>
                  ) : null}
                </Table.Td>
              </Table.Tr>,
              ...sortRows(group.items, accessors, sort.sortBy, sort.order).map((item) => {
                const reason = disabledReason(item);
                const check = (
                  <Checkbox
                    aria-label={labels.typeName(item.type)}
                    checked={selected.has(item.key)}
                    disabled={reason != null}
                    onChange={() => onToggleItem(item.key)}
                  />
                );
                const row = (
                  <Table.Tr key={item.key} data-key={item.key}>
                    <Table.Td>
                      {reason != null ? (
                        <Tooltip label={reason}>
                          <span>{check}</span>
                        </Tooltip>
                      ) : (
                        check
                      )}
                    </Table.Td>
                    <Table.Td>
                      <Text size="sm">
                        {view === "location"
                          ? labels.typeName(item.type)
                          : labels.locationName(item)}
                      </Text>
                      {view === "location" ? (
                        <Text size="xs" c="dimmed">
                          {labels.typeNote(item.type)}
                        </Text>
                      ) : null}
                      {item.error ? (
                        <Text size="xs" c={toneColor("danger")}>
                          {t("item.error", { error: item.error })}
                        </Text>
                      ) : null}
                      <Group gap="xs" mt={4} wrap="nowrap">
                        {item.type === "sources" ? (
                          <Button
                            size="compact-xs"
                            variant="light"
                            data-testid="open-sources-purge"
                            onClick={onOpenSourcesPurge}
                          >
                            {t("sourcesPurge.open")}
                          </Button>
                        ) : null}
                        {item.type === "database_backup" ? (
                          <Button
                            size="compact-xs"
                            variant="light"
                            aria-expanded={showBackups}
                            onClick={() => setShowBackups((value) => !value)}
                          >
                            {showBackups ? t("backups.hide") : t("backups.show")}
                          </Button>
                        ) : null}
                        {settingsFor(item.type)}
                      </Group>
                    </Table.Td>
                    <Table.Td maw={320}>
                      <Tooltip label={item.path} multiline maw={560}>
                        <Text size="xs" ff="monospace" truncate="end">
                          {item.path}
                        </Text>
                      </Tooltip>
                    </Table.Td>
                    <Table.Td ta="right" style={NOWRAP}>
                      <Text size="sm">{formatFileSize(item.size_bytes)}</Text>
                    </Table.Td>
                    <Table.Td ta="right" style={NOWRAP}>
                      <Text size="sm">{item.file_count}</Text>
                    </Table.Td>
                    <Table.Td style={NOWRAP}>
                      <Badge color={LEVEL_COLOR[item.level]} variant="light" styles={BADGE_STYLES}>
                        {labels.levelName(item.level)}
                      </Badge>
                    </Table.Td>
                  </Table.Tr>
                );
                // (fork) 数据库备份可展开看每一份
                if (item.type !== "database_backup" || !showBackups) return row;
                return [
                  row,
                  <Table.Tr key={`${item.key}:details`}>
                    <Table.Td />
                    <Table.Td colSpan={5}>
                      <BackupDetails />
                    </Table.Td>
                  </Table.Tr>,
                ];
              }),
            ];
          })}
        </Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}
