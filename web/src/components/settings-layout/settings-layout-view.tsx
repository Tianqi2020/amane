/**
 * 设置页的分组导航与页面内容 (本 fork 自加). 页与块由 layout.ts 登记, resolve.ts 套到运行时 schema 上.
 * settings.tsx 只负责取数、保存与确认弹窗, 布局全在这里, 方便以后合并上游时少冲突.
 */

import { NavLink, Paper, Select, Stack, Text } from "@mantine/core";
import { DiscardKeysCard } from "@/components/metadata/discard-keys-card"; // (fork)
import { type ReactNode, useEffect } from "react";
import { useTranslation } from "react-i18next";
import { ForumCard } from "@/components/forum/forum-card"; // (fork)
import { PerformerFlagCard } from "@/components/metadata/performer-flag-card";
import { LlmServiceCard } from "@/components/llm-service/llm-service-card";
import { ProxyExitStatusCard } from "@/components/proxy-exits/proxy-exit-status-card"; // (fork)
import { SurfsharkStatusCard } from "@/components/proxy-exits/surfshark-status-card"; // (fork)
import { DependencyPage } from "@/components/dependencies/dependency-page"; // (fork)
import { DependencyUpdatesBadge } from "@/components/dependencies/dependency-updates-badge"; // (fork)
import { SchemaForm } from "@/components/schema-form/schema-form";
import { TestModeCard } from "@/components/test-mode/test-mode-card";
import { FeatureVisibilityCard } from "@/components/ui-features/feature-visibility-card"; // (fork)
import { NameZhCard } from "@/components/localized-names/name-zh-card"; // (fork)
import { SettingsActionLinks } from "./settings-action-links";
import { OTHER_PAGE_ID, type ResolvedGroup, type ResolvedPage } from "./resolve";

/** 挂在某个 section 第一块上方的专属卡片. */
const SECTION_CARDS: Record<string, () => ReactNode> = {
  test_mode: () => <TestModeCard />,
  performer_flag: () => <PerformerFlagCard />,
  forum: () => <ForumCard />, // (fork)
  discard: () => <DiscardKeysCard />, // (fork)
  name_zh: () => <NameZhCard />, // (fork)
};

/** (fork) 挂在具名块上的卡片, 键是登记表里的块标题. */
const BLOCK_CARDS: Partial<Record<string, () => ReactNode>> = {
  proxyExits: () => <ProxyExitStatusCard />, // 代理池的出口状态
  surfshark: () => <SurfsharkStatusCard />,
  localService: () => <LlmServiceCard />, // 本机翻译服务
};

/** (fork) 设置块之外还有别的页签的页: 收到渲染好的设置块, 自己决定放在哪. */
const PAGE_SHELLS: Partial<Record<string, (settings: ReactNode) => ReactNode>> = {
  dependencies: (settings) => <DependencyPage settings={settings} />,
};

const blockDomId = (anchor: string) => `settings-block-${anchor}`;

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
    <Paper
      withBorder
      p="xs"
      w={220}
      // (fork) 分组栏比视口高时自己滚动: 贴在顶栏下方, 高度不超过视口, 不用把右侧内容滚到底.
      style={{
        position: "sticky",
        top: "calc(var(--app-shell-header-height, 0px) + 12px)",
        maxHeight: "calc(100dvh - var(--app-shell-header-height, 0px) - 24px)",
        overflowY: "auto",
        flexShrink: 0,
      }}
    >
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
                rightSection={page.id === "dependencies" ? <DependencyUpdatesBadge /> : undefined} // (fork)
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
  scrollTo,
  values,
  onSave,
  saving,
  serverErrors,
  saved,
}: {
  page: ResolvedPage;
  /** (fork) 打开时滚到的块锚点 (旧页 id 的链接并入合并页后落在对应块). */
  scrollTo?: string | null;
  values: Record<string, Record<string, unknown>>;
  onSave: (section: string, patch: Record<string, unknown>) => void;
  saving: boolean;
  serverErrors: Record<string, string>;
  /** (fork) 最近一次保存成功的 section 与时间, 交给对应表单在新值到达后重置. */
  saved?: { section: string; at: number };
}) {
  const label = useLabels();
  const single = page.blocks.length === 1;
  useEffect(() => {
    if (!scrollTo) return;
    const frame = requestAnimationFrame(() =>
      document
        .getElementById(blockDomId(scrollTo))
        ?.scrollIntoView({ block: "start", behavior: "auto" }),
    );
    return () => cancelAnimationFrame(frame);
  }, [scrollTo]);
  const blocks = page.blocks.map((block) => {
    const title = block.title ? label.block(block.title) : label.section(block.section);
    const note = block.title
      ? label.blockNote(block.title)
      : block.primary
        ? label.sectionNote(block.section)
        : "";
    const card =
      BLOCK_CARDS[block.title ?? ""] ?? // (fork)
      (block.primary ? SECTION_CARDS[block.section] : undefined);
    return (
      <Paper
        key={block.key}
        id={blockDomId(block.anchor)}
        withBorder
        p="md"
        style={{ scrollMarginTop: 12 }}
      >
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
        <SettingsActionLinks blockAnchor={block.anchor} />
        {card?.()}
        {/* (fork) 「显示的功能」整块是开关卡片, 切换即保存, 不走通用表单 */}
        {block.section === "ui" ? (
          <FeatureVisibilityCard />
        ) : (
          <SchemaForm
            schema={block.schema}
            prefix={block.section}
            values={values[block.section] ?? {}}
            i18nPrefix="settings:fields"
            actionsPlacement={single ? "affix" : "inline"}
            onSave={(patch) => onSave(block.section, patch)}
            saving={saving}
            serverErrors={serverErrors}
            savedAt={saved?.section === block.section ? saved.at : undefined}
            advancedKeys={block.advanced}
            advancedLabel={label.advanced}
          />
        )}
      </Paper>
    );
  });
  const shell = PAGE_SHELLS[page.id]; // (fork)
  return (
    <Stack gap="md">
      <Text fw={600} size="lg">
        {label.page(page)}
      </Text>
      {/* (fork) 「去执行」直达 */}
      <SettingsActionLinks pageId={page.id} />
      {page.id === OTHER_PAGE_ID && (
        <Text size="sm" c="dimmed">
          {label.otherNote}
        </Text>
      )}
      {shell ? shell(blocks) : blocks}
    </Stack>
  );
}
