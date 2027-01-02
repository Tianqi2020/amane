/**
 * 设置页的分组导航与页面内容 (本 fork 自加). 页与块由 layout.ts 登记, resolve.ts 套到运行时 schema 上.
 * settings.tsx 只负责取数、保存与确认弹窗, 布局全在这里, 方便以后合并上游时少冲突.
 */

import { Indicator, NavLink, Paper, Select, Stack, Tabs, Text } from "@mantine/core";
import { useNavigate } from "@tanstack/react-router"; // (fork)
import { type ReactNode, useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { ScrollTabsList } from "@/components/common/scroll-tabs-list"; // (fork)
import { ConnectionNavDot } from "@/components/connections/connection-alert"; // (fork)
import { CoverMarksPage } from "@/components/cover-marks/settings/cover-marks-page"; // (fork)
import { ForumCard } from "@/components/forum/forum-card"; // (fork)
import { CompilationCard } from "@/components/compilation/compilation-card"; // (fork)
import { TrashEmptyCard } from "@/components/library/trash-empty-card"; // (fork)
import { SoundCard } from "@/components/compilation/sound-card"; // (fork)
import { PerformerFlagCard } from "@/components/metadata/performer-flag-card";
import { LlmServiceCard } from "@/components/llm-service/llm-service-card";
import { ProxyExitStatusCard } from "@/components/proxy-exits/proxy-exit-status-card"; // (fork)
import { SurfsharkStatusCard } from "@/components/proxy-exits/surfshark-status-card"; // (fork)
import { DependencyPage } from "@/components/dependencies/dependency-page"; // (fork)
import { DependencyUpdatesBadge } from "@/components/dependencies/dependency-updates-badge"; // (fork)
import { NetworkCheckPage } from "@/components/network-check/network-check-page"; // (fork)
import { PluginsPanel } from "@/components/plugins/plugins-panel"; // (fork)
import { useUnsavedGuard } from "@/hooks/use-unsaved-guard"; // (fork)
import type { JSONSchemaObject } from "@/components/schema-form/schema"; // (fork)
import type { SaveError } from "@/components/schema-form/save-error"; // (fork)
import { SchemaForm } from "@/components/schema-form/schema-form";
import { AccessCard } from "@/components/auth/access-card"; // (fork)
import { TestModeCard } from "@/components/test-mode/test-mode-card";
import { FeatureVisibilityCard } from "@/components/ui-features/feature-visibility-card"; // (fork)
import { NameZhCard } from "@/components/localized-names/name-zh-card"; // (fork)
import { AccountsPage } from "./accounts-page"; // (fork)
import { SettingsActionLinks } from "./settings-action-links";
import { SettingsFocusContext, useFlashField } from "./settings-focus"; // (fork)
import { AddSiteAccount, SiteAccountForm, siteAccountSchema } from "./site-accounts"; // (fork)
import { siteCredentialSchema, SiteCredentialsForm } from "./site-credentials-form"; // (fork)
import {
  OTHER_PAGE_ID,
  type ResolvedBlock,
  type ResolvedGroup,
  type ResolvedPage,
} from "./resolve";

/** 挂在某个 section 第一块上方的专属卡片. */
const SECTION_CARDS: Record<string, () => ReactNode> = {
  test_mode: () => <TestModeCard />,
  access: () => <AccessCard />, // (fork) 已配对的浏览器与无人模式
  performer_flag: () => <PerformerFlagCard />,
  compilation: () => <CompilationCard />, // (fork)
  forum: () => <ForumCard />, // (fork)
  name_zh: () => <NameZhCard />, // (fork)
  trash: () => <TrashEmptyCard />, // (fork) 清空回收站
};

/** (fork) 挂在具名块上的卡片, 键是登记表里的块标题. */
const BLOCK_CARDS: Partial<Record<string, () => ReactNode>> = {
  proxyExits: () => <ProxyExitStatusCard />, // 代理池的出口状态
  surfshark: () => <SurfsharkStatusCard />,
  localService: () => <LlmServiceCard />, // 本机翻译服务
  compilationSound: () => <SoundCard />, // 合集识别的声纹
};

/** (fork) 各表单共用的取值与保存. */
interface FormSource {
  values: Record<string, Record<string, unknown>>;
  /** `onSaved` 只在这次提交存成功后调用, 交出它的表单才算自己存成了. */
  onSave: (section: string, patch: Record<string, unknown>, onSaved?: () => void) => void;
  saving: boolean;
  serverErrors: Record<string, string>;
  saveError?: SaveError;
}

/** (fork) 交给 PAGE_SHELLS 的内容. */
interface ShellContext extends FormSource {
  /** 整份设置的 schema. */
  root: JSONSchemaObject;
  /** 排好的设置块. */
  settings: ReactNode;
  /** 按锚点取一个块的表单, 不带边框与标题; 当前没有这个块时为 null. */
  form: (anchor: string) => ReactNode;
  /** 地址指定的块锚点、设置路径与第几次跳转. */
  anchor: string | null;
  focus: string | null;
  nonce: string;
}

/** (fork) 设置块之外还有别的内容的页: 收到渲染好的设置块, 自己决定放在哪. */
const PAGE_SHELLS: Partial<Record<string, (context: ShellContext) => ReactNode>> = {
  accounts: (context) => (
    <AccountsPage
      renderBlock={context.form}
      renderSite={(site, account) => {
        const form = {
          root: context.root,
          site,
          values: context.values.scraping ?? {},
          onSave: context.onSave,
          saving: context.saving,
          serverErrors: context.serverErrors,
        };
        if (account !== null) return <SiteAccountForm {...form} account={account} />;
        if (siteCredentialSchema(context.root, site) === null) return null;
        return (
          <>
            <SiteCredentialsForm {...form} />
            {siteAccountSchema(context.root, site) !== null && <AddSiteAccount {...form} />}
          </>
        );
      }}
      anchor={context.anchor}
      focus={context.focus}
      nonce={context.nonce}
    />
  ),
  cover_marks: () => <CoverMarksPage />,
  dependencies: (context) => <DependencyPage settings={context.settings} />,
  network: (context) => (
    <>
      {context.settings}
      <NetworkCheckPage />
    </>
  ),
  plugins: () => <PluginsPanel />,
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
    blockTitle: (block: ResolvedBlock) =>
      block.title
        ? t(`layout.blocks.${block.title}` as never, { defaultValue: block.title })
        : t(`tabs.${block.section}` as never, { defaultValue: block.section }),
    blockNote: (key: string) => t(`layout.blockNotes.${key}` as never, { defaultValue: "" }),
    sectionNote: (key: string) => t(`sections.${key}` as never, { defaultValue: "" }),
    advanced: t("layout.advanced"),
    otherNote: t("layout.otherNote"),
  };
}

/** (fork) 分页栏里某一页右侧的提示. */
const NAV_MARKS: Partial<Record<string, () => ReactNode>> = {
  accounts: () => <ConnectionNavDot />, // 有登录或连接出错
  dependencies: () => <DependencyUpdatesBadge />,
};

export function SettingsNav({
  groups,
  current,
  narrow,
  onSelect,
  search,
}: {
  groups: ResolvedGroup[];
  current: string;
  narrow: boolean;
  onSelect: (pageId: string) => void;
  /** (fork) 分页栏上方的搜索框. */
  search?: ReactNode;
}) {
  const label = useLabels();
  if (narrow) {
    // 窄屏侧栏与表单无法并排: 220px 固定导航会把字段压到几十像素宽.
    return (
      <Stack gap="xs" w="100%">
        {search}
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
      </Stack>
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
      {search}
      <Stack gap={2} mt={search ? "xs" : undefined}>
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
                rightSection={NAV_MARKS[page.id]?.()} // (fork)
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

/** (fork) 一个块的卡片与表单 (不含边框与标题). */
function BlockForm({
  block,
  source,
  affix = false,
  onDirtyChange,
}: {
  block: ResolvedBlock;
  source: FormSource;
  affix?: boolean;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const label = useLabels();
  const { values, onSave, saving, serverErrors, saveError } = source;
  const note = block.title
    ? label.blockNote(block.title)
    : block.primary
      ? label.sectionNote(block.section)
      : "";
  const card =
    BLOCK_CARDS[block.title ?? ""] ?? // (fork)
    (block.primary ? SECTION_CARDS[block.section] : undefined);
  return (
    <>
      {note ? (
        <Text size="sm" c="dimmed" mb="md">
          {note}
        </Text>
      ) : null}
      <SettingsActionLinks blockAnchor={block.anchor} />
      {card?.()}
      {/* (fork) 「显示的功能」整块是开关卡片, 切换即保存, 不走通用表单 */}
      {block.section === "ui" && block.primary ? (
        <FeatureVisibilityCard />
      ) : (
        <SchemaForm
          schema={block.schema}
          prefix={block.section}
          values={values[block.section] ?? {}}
          i18nPrefix="settings:fields"
          actionsPlacement={affix ? "affix" : "inline"}
          onSave={(patch, onSaved) => onSave(block.section, patch, onSaved)}
          saving={saving}
          serverErrors={serverErrors}
          saveError={saveError}
          deepPatch
          advancedKeys={block.advanced}
          advancedLabel={label.advanced}
          onDirtyChange={onDirtyChange}
        />
      )}
    </>
  );
}

/** (fork) 很长的页: 各块排成分段, 一次看一段. 没显示的段仍挂载, 没保存的内容不丢, 分段标签上标点. */
function SectionedBlocks({
  page,
  source,
  anchor,
}: {
  page: ResolvedPage;
  source: FormSource;
  anchor: string | null;
}) {
  const label = useLabels();
  const { t } = useTranslation("settings");
  const navigate = useNavigate();
  const [dirty, setDirty] = useState<ReadonlySet<string>>(new Set());
  const reporters = useMemo(
    () =>
      new Map(
        page.blocks.map((block) => [
          block.anchor,
          (value: boolean) =>
            setDirty((before) => {
              if (before.has(block.anchor) === value) return before;
              const next = new Set(before);
              if (value) next.add(block.anchor);
              else next.delete(block.anchor);
              return next;
            }),
        ]),
      ),
    [page.blocks],
  );
  // (fork) 藏起来的段里副作用是停掉的, 它自己的离开提醒不在: 由这里按各段的标记拦.
  useUnsavedGuard(dirty.size > 0 && !source.saving);
  return (
    <Tabs
      value={anchor ?? page.blocks[0]?.anchor ?? null}
      onChange={(next) => {
        if (next)
          void navigate({
            to: "/settings",
            search: { section: page.id, block: next },
            replace: true,
          });
      }}
      keepMounted
    >
      <ScrollTabsList mb="md">
        {page.blocks.map((block) => (
          <Tabs.Tab
            key={block.key}
            value={block.anchor}
            rightSection={
              dirty.has(block.anchor) ? (
                <Indicator inline size={8} color="yellow" position="middle-center">
                  <span
                    role="img"
                    aria-label={t("layout.unsaved")}
                    style={{ display: "inline-block", width: 8, height: 8 }}
                  />
                </Indicator>
              ) : undefined
            }
          >
            {label.blockTitle(block)}
          </Tabs.Tab>
        ))}
      </ScrollTabsList>
      {page.blocks.map((block) => (
        <Tabs.Panel key={block.key} value={block.anchor}>
          <Paper id={blockDomId(block.anchor)} withBorder p="md">
            <BlockForm block={block} source={source} onDirtyChange={reporters.get(block.anchor)} />
          </Paper>
        </Tabs.Panel>
      ))}
    </Tabs>
  );
}

export function SettingsPageBody({
  page,
  root,
  scrollTo = null,
  focus = null,
  nonce = "",
  ...source
}: FormSource & {
  page: ResolvedPage;
  /** (fork) 整份设置的 schema. */
  root: JSONSchemaObject;
  /** (fork) 打开时滚到的块锚点 (旧页 id 的链接并入合并页后落在对应块). */
  scrollTo?: string | null;
  /** (fork) 打开时跳到的那一项设置 (`?field=`). */
  focus?: string | null;
  /** (fork) 这次跳转的标记: 变了就再跳一次. */
  nonce?: string;
}) {
  const label = useLabels();
  const single = page.blocks.length === 1;
  const sectioned = page.sectioned === true && page.blocks.length > 1;
  useFlashField(focus, nonce);
  useEffect(() => {
    // 指到某一项时由 useFlashField 滚动; 分段页切到那一段就在顶部.
    if (!scrollTo || focus || sectioned) return;
    const frame = requestAnimationFrame(() =>
      document
        .getElementById(blockDomId(scrollTo))
        ?.scrollIntoView({ block: "start", behavior: "auto" }),
    );
    return () => cancelAnimationFrame(frame);
  }, [scrollTo, focus, sectioned, nonce]);
  const settings = sectioned ? (
    <SectionedBlocks page={page} source={source} anchor={scrollTo} />
  ) : (
    page.blocks.map((block) => (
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
            {label.blockTitle(block)}
          </Text>
        )}
        <BlockForm block={block} source={source} affix={single} />
      </Paper>
    ))
  );
  const shell = PAGE_SHELLS[page.id]; // (fork)
  return (
    <SettingsFocusContext.Provider value={focus}>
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
        {shell
          ? shell({
              ...source,
              root,
              settings,
              form: (anchor) => {
                const block = page.blocks.find((item) => item.anchor === anchor);
                return block ? <BlockForm block={block} source={source} /> : null;
              },
              anchor: scrollTo,
              focus,
              nonce,
            })
          : settings}
      </Stack>
    </SettingsFocusContext.Provider>
  );
}
