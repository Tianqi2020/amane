import { Box, Button, Group, Stack, Text } from "@mantine/core";
import { EnumToggle } from "@/components/common/enum-toggle";

/** 每组选中的标签 (组名 -> 标签). 没选的组不参与筛选. */
export type KeyTagSelection = Record<string, string[]>;

/**
 * 按标签筛选字典的 key: 组内选了多个取并集, 组与组之间取交集; 一个都没选时全部保留.
 * 没在 ``keyTags`` 里的 key 只在没有任何筛选时显示.
 */
export function filterKeysByTags(
  keys: readonly string[],
  keyTags: Record<string, string[]>,
  selection: KeyTagSelection,
): string[] {
  const active = Object.values(selection).filter((tags) => tags.length > 0);
  if (active.length === 0) return [...keys];
  return keys.filter((key) => {
    const tags = keyTags[key] ?? [];
    return active.every((group) => group.some((tag) => tags.includes(tag)));
  });
}

interface DictKeyTagFilterProps {
  groups: readonly { group: string; tags: string[] }[];
  keyTags: Record<string, string[]>;
  selection: KeyTagSelection;
  onChange: (next: KeyTagSelection) => void;
  tagLabel: (tag: string) => string;
  groupLabel: (group: string) => string;
  clearLabel: string;
}

/** 标签页上方的分类筛选: 每组一行多选按钮, 按钮上带该标签的条目数. */
export function DictKeyTagFilter({
  groups,
  keyTags,
  selection,
  onChange,
  tagLabel,
  groupLabel,
  clearLabel,
}: DictKeyTagFilterProps) {
  const counts = new Map<string, number>();
  for (const tags of Object.values(keyTags)) {
    for (const tag of tags) counts.set(tag, (counts.get(tag) ?? 0) + 1);
  }
  const hasSelection = Object.values(selection).some((tags) => tags.length > 0);

  return (
    <Stack gap={6}>
      {groups.map(({ group, tags }) => {
        const options = tags.filter((tag) => (counts.get(tag) ?? 0) > 0);
        if (options.length === 0) return null;
        return (
          <Group key={group} gap="xs" wrap="nowrap" align="center">
            <Text size="sm" c="dimmed" w={40} style={{ flexShrink: 0 }}>
              {groupLabel(group)}
            </Text>
            <Box miw={0} style={{ flex: 1 }}>
              <EnumToggle
                multiple
                ariaLabel={groupLabel(group)}
                options={options}
                value={selection[group] ?? []}
                getLabel={(tag) => `${tagLabel(tag)} ${counts.get(tag) ?? 0}`}
                onChange={(next) => onChange({ ...selection, [group]: next })}
              />
            </Box>
          </Group>
        );
      })}
      {hasSelection && (
        <Group>
          <Button size="compact-xs" variant="light" onClick={() => onChange({})}>
            {clearLabel}
          </Button>
        </Group>
      )}
    </Stack>
  );
}
