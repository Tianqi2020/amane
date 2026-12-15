/**
 * 设置页的分组导航与页面内容 (本 fork 自加). 页与块由 layout.ts 登记, resolve.ts 套到运行时 schema 上.
 * settings.tsx 只负责取数、保存与确认弹窗, 布局全在这里, 方便以后合并上游时少冲突.
 */

import { Anchor, NavLink, Paper, Select, Stack, Text } from "@mantine/core";
import { useNavigate } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { JAVLIBRARY_SYNC_PAGE_ID } from "@/components/javlibrary-sync/javlibrary-sync-panel";
import { PerformerFlagCard } from "@/components/metadata/performer-flag-card";
import { DiscardMovieNfoCard } from "@/components/metadata/discard-movie-nfo-card";
import { LlmServiceCard } from "@/components/llm-service/llm-service-card";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { TestModeCard } from "@/components/test-mode/test-mode-card";
import { OTHER_PAGE_ID, type ResolvedGroup, type ResolvedPage } from "./resolve";

/** 挂在某个 section 第一块上方的专属卡片. */
const SECTION_CARDS: Record<string, () => ReactNode> = {
  test_mode: () => <TestModeCard />,
  llm: () => <LlmServiceCard />,
  discard: () => <DiscardMovieNfoCard />,
  performer_flag: () => <PerformerFlagCard />,
};

function useLabels() {
  const { t } = useTranslation("settings");
  // 页 / 组 / 块 id 来自登记表、section 名来自运行时 schema, 都是动态键 (动态表单例外).
  return {
    group: (id: string) => t(`layout.groups.${id}` as never, { defaultValue: id }),
    page: (page: ResolvedPage) =>
      t(`layout.pages.${page.id}` as never, {
        defaultValue: t(`tabs.${page.id}` as never, { defaultValue: page.id }),
      }),
    section: (key: string) => t(`tabs.${key}` as never, { defaultValue: key }),
    block: (key: string) => t(`layout.blocks.${key}` as never, { defaultValue: key }),
    blockNote: (key: string) => t(`layout.blockNotes.${key}` as never, { defaultValue: "" }),
    sectionNote: (key: string) => t(`sections.${key}` as never, { defaultValue: "" }),
    advanced: t("layout.advanced"),
    otherNote: t("layout.otherNote"),
  };
}

export function SettingsNav({
  groups,
  current,
  narrow,
  onSelect,
}: {
  groups: ResolvedGroup[];
  current: string;
  narrow: boolean;
  onSelect: (pageId: string) => void;
}) {
  const label = useLabels();
  if (narrow) {
    // 窄屏侧栏与表单无法并排: 220px 固定导航会把字段压到几十像素宽.
    return (
      <Select
        w="100%"
        allowDeselect={false}
        value={current}
        onChange={(id) => {
          if (id) onSelect(id);
        }}
        data={groups.map((group) => ({
          group: label.group(group.id),
          items: group.pages.map((page) => ({ value: page.id, label: label.page(page) })),
        }))}
      />
    );
  }
  return (
    <Paper withBorder p="xs" w={220} style={{ position: "sticky", top: 12, flexShrink: 0 }}>
      <Stack gap={2}>
        {groups.map((group, index) => (
          <Stack key={group.id} gap={2} mt={index === 0 ? 0 : "sm"}>
            <Text size="xs" fw={600} c="dimmed" px="sm" tt="uppercase">
              {label.group(group.id)}
            </Text>
            {group.pages.map((page) => (
              <NavLink
                key={page.id}
                label={label.page(page)}
                active={current === page.id}
                onClick={() => onSelect(page.id)}
                variant="filled"
                style={{ borderRadius: "var(--mantine-radius-md)" }}
              />
            ))}
          </Stack>
        ))}
      </Stack>
    </Paper>
  );
}

export function SettingsPageBody({
  page,
  values,
  onSave,
  saving,
  serverErrors,
}: {
  page: ResolvedPage;
  values: Record<string, Record<string, unknown>>;
  onSave: (section: string, patch: Record<string, unknown>) => void;
  saving: boolean;
  serverErrors: Record<string, string>;
}) {
  const label = useLabels();
  const { t } = useTranslation("settings");
  const navigate = useNavigate();
  const single = page.blocks.length === 1;
  // 「JavLibrary 同步」已移到订阅源页 (抽屉); 这里只留指引, 登记表里仍保留这一页 (字段照常登记, 旧链接与导航不断).
  if (page.id === JAVLIBRARY_SYNC_PAGE_ID) {
    return (
      <Stack gap="md">
        <Text fw={600} size="lg">
          {label.page(page)}
        </Text>
        <Paper withBorder p="md">
          <Text size="sm" mb="xs">
            {t("javlibrarySync.moved.body")}
          </Text>
          <Anchor
            component="button"
            type="button"
            size="sm"
            onClick={() => void navigate({ to: "/feeds/sources", search: { panel: "javlibrary" } })}
          >
            {t("javlibrarySync.moved.link")}
          </Anchor>
        </Paper>
      </Stack>
    );
  }
  return (
    <Stack gap="md">
      <Text fw={600} size="lg">
        {label.page(page)}
      </Text>
      {page.id === OTHER_PAGE_ID && (
        <Text size="sm" c="dimmed">
          {label.otherNote}
        </Text>
      )}
      {page.blocks.map((block) => {
        const title = block.title ? label.block(block.title) : label.section(block.section);
        const note = block.title
          ? label.blockNote(block.title)
          : block.primary
            ? label.sectionNote(block.section)
            : "";
        const card = block.primary ? SECTION_CARDS[block.section] : undefined;
        return (
          <Paper key={block.key} withBorder p="md">
            {/* 只有一块时页名就是标题, 不再重复 */}
            {!single && (
              <Text fw={600} mb="md">
                {title}
              </Text>
            )}
            {note ? (
              <Text size="sm" c="dimmed" mb="md">
                {note}
              </Text>
            ) : null}
            {card?.()}
            <SchemaForm
              schema={block.schema}
              prefix={block.section}
              values={values[block.section] ?? {}}
              i18nPrefix="settings:fields"
              actionsPlacement={single ? "affix" : "inline"}
              onSave={(patch) => onSave(block.section, patch)}
              saving={saving}
              serverErrors={serverErrors}
              advancedKeys={block.advanced}
              advancedLabel={label.advanced}
            />
          </Paper>
        );
      })}
    </Stack>
  );
}
