/**
 * 把登记表 (layout.ts) 套到运行时拿到的设置 schema 上, 得到实际显示的分组、页与块.
 *
 * - 登记了但 schema 里没有的 section / 字段: 跳过 (上游删了或改名; 编译期检查会先报出来).
 * - schema 里有但没登记的可见字段: 每个 section 一块, 落到最后的「其它」页.
 * - 同一字段登记了两次: 只放在第一次出现的块里.
 */

import { isHidden, type JSONSchemaObject } from "@/components/schema-form/schema";
import { type LayoutBlock, SETTINGS_LAYOUT } from "./layout";

export const OTHER_GROUP_ID = "other";
export const OTHER_PAGE_ID = "other";

export interface ResolvedBlock {
  /** 页内唯一, 作 React key. */
  key: string;
  section: string;
  /** 只含本块字段的 section schema (hidden 字段在整块时保留, 由表单自己隐藏). */
  schema: JSONSchemaObject;
  advanced: string[];
  /** settings:layout.blocks.* 的键; 没有则用 section 名. */
  title: string | null;
  /** (fork) 块在页内的锚点 (DOM id `settings-block-<anchor>`): 有 title 用 title, 否则用 section 名; 页内唯一. */
  anchor: string;
  /** 这个 section 在整个设置页里第一次出现的块 (挂 section 专属卡片与说明). */
  primary: boolean;
}

export interface ResolvedPage {
  id: string;
  groupId: string;
  blocks: ResolvedBlock[];
  /** (fork) 来自登记表的 hidden: 不进侧栏与分页. */
  hidden?: boolean;
  /** (fork) 各块排成分段, 一次看一段. */
  sectioned?: boolean;
}

export interface ResolvedGroup {
  id: string;
  pages: ResolvedPage[];
}

function visibleFields(sectionSchema: JSONSchemaObject): string[] {
  const props = sectionSchema.properties ?? {};
  return Object.entries(props)
    .filter(([, sub]) => typeof sub !== "boolean" && !isHidden(sub))
    .map(([key]) => key);
}

function pick(sectionSchema: JSONSchemaObject, keys: string[]): JSONSchemaObject {
  const props = sectionSchema.properties ?? {};
  const out: NonNullable<JSONSchemaObject["properties"]> = {};
  for (const key of keys) {
    const field = props[key];
    if (field === undefined) continue;
    // (fork) 决定显不显示的那一项不在同一块里 (如 claude 的位置在「依赖项」, 裁决方式在「账号与密钥」): 本块照常显示.
    const when = typeof field === "boolean" ? undefined : field["x-visible-when"];
    out[key] =
      when && typeof field !== "boolean" && !keys.includes(when.field)
        ? { ...field, "x-visible-when": undefined }
        : field;
  }
  return { ...sectionSchema, properties: out } as JSONSchemaObject;
}

export function resolveSettingsLayout(root: JSONSchemaObject): ResolvedGroup[] {
  const sections = new Map<string, JSONSchemaObject>();
  for (const [key, sub] of Object.entries(root.properties ?? {})) {
    if (typeof sub === "boolean" || isHidden(sub)) continue;
    sections.set(key, sub);
  }
  const claimed = new Map<string, Set<string>>();
  const seenSection = new Set<string>();
  const claim = (section: string) => {
    let set = claimed.get(section);
    if (!set) {
      set = new Set();
      claimed.set(section, set);
    }
    return set;
  };

  const groups: ResolvedGroup[] = [];
  for (const group of SETTINGS_LAYOUT) {
    const pages: ResolvedPage[] = [];
    for (const page of group.pages) {
      const blocks: ResolvedBlock[] = [];
      const secondary = "secondary" in page && page.secondary === true; // (fork)
      const listed: readonly LayoutBlock[] = page.blocks;
      listed.forEach((block, index) => {
        const sectionSchema = sections.get(block.section);
        if (!sectionSchema) return;
        const taken = claim(block.section);
        const whole = !("fields" in block);
        const wanted: string[] = whole
          ? Object.keys(sectionSchema.properties ?? {})
          : [...(block as { fields: readonly string[] }).fields];
        const keys = wanted.filter(
          (key) => !taken.has(key) && key in (sectionSchema.properties ?? {}),
        );
        if (keys.length === 0) return;
        for (const key of keys) taken.add(key);
        const advanced = (
          "advanced" in block ? [...(block.advanced as readonly string[])] : []
        ).filter((key) => keys.includes(key));
        blocks.push({
          key: `${block.section}-${index}`,
          section: block.section,
          schema: pick(sectionSchema, keys),
          advanced,
          title: "title" in block ? (block.title as string) : null,
          anchor: "title" in block ? (block.title as string) : block.section,
          primary: !secondary && !seenSection.has(block.section),
        });
        if (!secondary) seenSection.add(block.section);
      });
      // (fork) panel 页没有登记字段, 内容由界面给.
      if (blocks.length > 0 || ("panel" in page && page.panel === true))
        pages.push({
          id: page.id,
          groupId: group.id,
          blocks,
          hidden: "hidden" in page && page.hidden === true,
          sectioned: "sectioned" in page && page.sectioned === true,
        });
    }
    if (pages.length > 0) groups.push({ id: group.id, pages });
  }

  // 没登记的可见字段 → 「其它」页
  const otherBlocks: ResolvedBlock[] = [];
  for (const [section, sectionSchema] of sections) {
    const taken = claimed.get(section) ?? new Set<string>();
    const rest = visibleFields(sectionSchema).filter((key) => !taken.has(key));
    if (rest.length === 0) continue;
    otherBlocks.push({
      key: `${section}-other`,
      section,
      schema: pick(sectionSchema, rest),
      advanced: [],
      title: null,
      anchor: section,
      primary: !seenSection.has(section),
    });
    seenSection.add(section);
  }
  if (otherBlocks.length > 0) {
    groups.push({
      id: OTHER_GROUP_ID,
      pages: [{ id: OTHER_PAGE_ID, groupId: OTHER_GROUP_ID, blocks: otherBlocks }],
    });
  }
  return groups;
}

/** (fork) 已并入别页的旧页 id -> 现在所在的页与块锚点 (块锚点见 `ResolvedBlock.anchor`; 旧 section 名由下面按 section 查找, 不用登记). */
const LEGACY_PAGE_IDS: Readonly<Record<string, { page: string; anchor?: string }>> = {
  checks: { page: "nfo", anchor: "organizeChecks" }, // 「整理前检查」拆到 NFO 页 / 图片页 / 任务页
  scraping: { page: "sources" }, // section 名; 「站点」页排在前面, 旧链接指的是来源顺序
  connections: { page: "accounts" }, // 「登录与连接」
  r18: { page: "sites", anchor: "r18" },
  art: { page: "images", anchor: "watermark" }, // 「水印与超分」
  performer_flag: { page: "actor_scraping", anchor: "performer_flag" },
  unmask: { page: "names", anchor: "unmask" },
  facet_names: { page: "names", anchor: "facet_names" },
  facet_dedup: { page: "names", anchor: "facet_dedup" },
  library_defaults: { page: "nfo", anchor: "library_defaults" },
  discard: { page: "cleanup", anchor: "discard" },
  agent: { page: "llm", anchor: "agent" }, // 「智能体与语义检索」
  reviews: { page: "ruling", anchor: "reviews" },
  test_mode: { page: "ui", anchor: "test_mode" },
  library_view: { page: "ui", anchor: "completeness" }, // 「片库显示」
};

function withAnchor(page: ResolvedPage, anchor: string | null | undefined): SettingsTarget {
  return {
    page,
    anchor: anchor && page.blocks.some((item) => item.anchor === anchor) ? anchor : null,
  };
}

export interface SettingsTarget {
  page: ResolvedPage;
  /** 要滚到的块锚点; 没有则停在页顶. */
  anchor: string | null;
}

/**
 * 网址参数 `?section=` (与可选的 `block=`) 对应的落点: 先按页 id, 再按已并走的旧页 id (落到合并后的页与块),
 * 再按 section 名 (旧链接, 如 `?section=legacy_cleanup`) 找这个 section 第一次出现的块; 都找不到时回到第一页.
 */
export function findSettingsTarget(
  groups: ResolvedGroup[],
  id: string | undefined,
  block?: string,
): SettingsTarget | null {
  // (fork) hidden 页不可作为设置页落点.
  const pages = groups.flatMap((group) => group.pages).filter((page) => !page.hidden);
  if (id) {
    const byId = pages.find((page) => page.id === id);
    // (fork) 块搬到了别的页 (如 `sites` 的代理池搬到 `network`): 跟着块走.
    const moved =
      byId && block && !byId.blocks.some((item) => item.anchor === block)
        ? pages.find((page) => page.blocks.some((item) => item.anchor === block))
        : undefined;
    if (moved) return withAnchor(moved, block);
    if (byId) return withAnchor(byId, block);
    const legacy = LEGACY_PAGE_IDS[id];
    const byLegacy = legacy ? pages.find((page) => page.id === legacy.page) : undefined;
    if (legacy && byLegacy) return withAnchor(byLegacy, legacy.anchor);
    for (const page of pages) {
      const hit = page.blocks.find((item) => item.section === id && item.primary);
      if (hit) return withAnchor(page, hit.anchor);
    }
  }
  const first = pages[0];
  return first ? { page: first, anchor: null } : null;
}

export function findSettingsPage(
  groups: ResolvedGroup[],
  id: string | undefined,
): ResolvedPage | null {
  return findSettingsTarget(groups, id)?.page ?? null;
}
