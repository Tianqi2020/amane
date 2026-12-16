/**
 * 把登记表 (layout.ts) 套到运行时拿到的设置 schema 上, 得到实际显示的分组、页与块.
 *
 * - 登记了但 schema 里没有的 section / 字段: 跳过 (上游删了或改名; 编译期检查会先报出来).
 * - schema 里有但没登记的可见字段: 每个 section 一块, 落到最后的「其它」页.
 * - 同一字段登记了两次: 只放在第一次出现的块里.
 */

import { isHidden, type JSONSchemaObject } from "@/components/schema-form/schema";
import { SETTINGS_LAYOUT } from "./layout";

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
  /** 这个 section 在整个设置页里第一次出现的块 (挂 section 专属卡片与说明). */
  primary: boolean;
}

export interface ResolvedPage {
  id: string;
  groupId: string;
  blocks: ResolvedBlock[];
  /** (fork) 来自登记表的 hidden: 不进侧栏与分页. */
  hidden?: boolean;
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
  for (const key of keys) if (key in props) out[key] = props[key];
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
      page.blocks.forEach((block, index) => {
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
          primary: !seenSection.has(block.section),
        });
        seenSection.add(block.section);
      });
      if (blocks.length > 0)
        pages.push({
          id: page.id,
          groupId: group.id,
          blocks,
          hidden: "hidden" in page && page.hidden === true,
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

/** (fork) 已并入别页的旧页 id -> 现在所在的页 (旧 section 名由下面按 section 查找, 不用登记). */
const LEGACY_PAGE_IDS: Readonly<Record<string, string>> = {
  checks: "nfo", // 「整理前检查」拆到 NFO 页 / 图片页 / 任务页
};

/**
 * 网址参数 `?section=` 对应的页: 先按页 id, 再按 section 名 (旧链接, 如 `?section=legacy_cleanup`)
 * 找这个 section 第一次出现的页; 都找不到时回到第一页.
 */
export function findSettingsPage(
  groups: ResolvedGroup[],
  id: string | undefined,
): ResolvedPage | null {
  // (fork) hidden 页不可作为设置页落点.
  const pages = groups.flatMap((group) => group.pages).filter((page) => !page.hidden);
  if (id) {
    const byId = pages.find((page) => page.id === (LEGACY_PAGE_IDS[id] ?? id));
    if (byId) return byId;
    const bySection = pages.find((page) =>
      page.blocks.some((block) => block.section === id && block.primary),
    );
    if (bySection) return bySection;
  }
  return pages[0] ?? null;
}
