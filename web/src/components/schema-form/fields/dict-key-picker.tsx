// (fork) 条目很多的字典 (如七十多个站点): 左边竖排清单加搜索框, 右边是选中那一条. 窄屏换成可搜索的下拉.
import { CloseButton, Group, NavLink, Paper, Select, Stack, Text, TextInput } from "@mantine/core";
import { IconSearch } from "@tabler/icons-react";
import { useEffect, useRef, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { foldText } from "@/lib/fold-text";

export function filterKeys(
  keys: readonly string[],
  getLabel: (key: string) => string,
  term: string,
): string[] {
  const wanted = foldText(term);
  if (wanted === "") return [...keys];
  return keys.filter(
    (key) => foldText(key).includes(wanted) || foldText(getLabel(key)).includes(wanted),
  );
}

export function DictKeyPicker({
  keys,
  active,
  term,
  onTermChange,
  getLabel,
  onSelect,
  children,
}: {
  /** 已按标签与搜索词筛过的条目. */
  keys: readonly string[];
  active: string;
  term: string;
  onTermChange: (term: string) => void;
  getLabel: (key: string) => string;
  onSelect: (key: string) => void;
  /** 选中那一条的内容. */
  children: ReactNode;
}) {
  const { t } = useTranslation("common");
  const narrow = useNarrowViewport("md");
  const listRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const list = listRef.current;
    const row = list?.querySelector<HTMLElement>("[data-active]");
    if (!list || !row) return;
    // 只滚清单自己, 不带动整页.
    if (row.offsetTop < list.scrollTop || row.offsetTop > list.scrollTop + list.clientHeight - 40)
      list.scrollTop = Math.max(0, row.offsetTop - list.clientHeight / 2);
  }, [active]);

  if (narrow) {
    return (
      <Stack gap="xs">
        <Select
          searchable
          allowDeselect={false}
          aria-label={t("dictField.filter")}
          value={active || null}
          onChange={(key) => {
            if (key) onSelect(key);
          }}
          data={keys.map((key) => ({ value: key, label: getLabel(key) }))}
        />
        <Paper withBorder radius="md" p="sm">
          {children}
        </Paper>
      </Stack>
    );
  }
  return (
    <Group align="flex-start" gap="md" wrap="nowrap">
      <Stack gap="xs" w={200} style={{ flexShrink: 0 }}>
        <TextInput
          value={term}
          onChange={(e) => onTermChange(e.currentTarget.value)}
          placeholder={t("dictField.filter")}
          aria-label={t("dictField.filter")}
          leftSection={<IconSearch size={14} />}
          rightSection={
            term ? (
              <CloseButton
                size="sm"
                aria-label={t("dictField.clearFilter")}
                onClick={() => onTermChange("")}
              />
            ) : null
          }
          // 表单里按回车会提交, 这里只是筛选.
          onKeyDown={(e) => {
            if (e.key === "Enter") e.preventDefault();
          }}
        />
        <Paper withBorder radius="md" p={4}>
          <div
            ref={listRef}
            style={{ position: "relative", maxHeight: 520, overflowY: "auto" }}
            data-testid="dict-key-list"
          >
            {keys.length === 0 && (
              <Text size="sm" c="dimmed" p="xs">
                {t("dictField.noMatch")}
              </Text>
            )}
            {keys.map((key) => (
              <NavLink
                key={key}
                component="button"
                type="button"
                label={getLabel(key)}
                active={key === active}
                variant="filled"
                py={6}
                style={{ borderRadius: "var(--mantine-radius-sm)" }}
                onClick={() => onSelect(key)}
              />
            ))}
          </div>
        </Paper>
      </Stack>
      <Paper withBorder radius="md" p="md" style={{ flex: 1, minWidth: 0 }}>
        {children}
      </Paper>
    </Group>
  );
}
