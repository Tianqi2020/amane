/**
 * (fork) 设置里的搜索: 把登记表、schema 与界面文案编成索引, 按词匹配并排序. 纯函数, 界面在 settings-search-results.tsx.
 *
 * 能搜到的有: 每一项设置 (名称、说明、可选值、所在的页与块、配置路径)、每个站点及它的每一项, 以及设置页本身 (含改名、并页前的旧名).
 * 每个词都要对得上才算命中; 同义词见 SYNONYMS.
 */
import {
  isDict,
  isHidden,
  isObject,
  isVisibleForKey,
  type JSONSchemaObject,
} from "@/components/schema-form/schema";
import { foldText } from "@/lib/fold-text";
import type { ResolvedGroup, ResolvedPage } from "./resolve";
import { SITE_CONFIG_PATH, siteCredentialKeys } from "./site-credential-keys";

/** 点结果后去哪: 设置页的某处, 或 (JavLibrary 同步的设置在「订阅源」页里) 别的页面. */
export type SettingsHitTarget =
  | { to: "/settings"; search: { section: string; block?: string; field?: string } }
  | { to: "/feeds/sources"; search: { panel: "javlibrary" } };

export interface SettingEntry {
  /** 索引内唯一. */
  id: string;
  /** 所在的页, 结果按它分组. */
  pageId: string;
  pageLabel: string;
  label: string;
  /** 从块到上级字段, 不含页名与自己. */
  trail: string[];
  description: string;
  target: SettingsHitTarget;
  /** 整页的条目. */
  whole?: true;
  /** 站点条目: 要有一个词对上站点名才算命中, 免得每个站都列一遍. */
  siteWords?: string;
  /** 比对用的文本 (已折叠). */
  words: { label: string; near: string; page: string; far: string };
}

export interface SettingsTexts {
  page: (page: ResolvedPage) => string;
  block: (block: ResolvedPage["blocks"][number]) => string;
  /** 页与块的旧名、别名, 用竖线隔开. */
  aliases: (id: string) => string;
  /** 块的说明. */
  blockNote: (block: ResolvedPage["blocks"][number]) => string;
  /** 一项设置的名称与说明; `path` 里字典条目写成 `$`. */
  field: (path: string, schema: JSONSchemaObject) => { label: string; description: string };
  /** 一项设置的可选值名称. */
  options: (path: string) => string[];
  /** 站点显示名. */
  site: (key: string) => string;
  /** 「每个站点」. */
  everySite: string;
  /** 站点条目自己的说明. */
  siteAll: string;
}

/** 界面上的叫法与别的常见叫法; 同一组里搜哪个都行. */
const SYNONYMS: readonly (readonly string[])[] = [
  ["密钥", "api key", "apikey", "api token", "token", "令牌", "key"],
  ["密码", "password", "口令"],
  ["账号", "用户名", "帐号", "登录", "login", "user"],
  ["cookie", "登录"],
  ["代理", "proxy", "出口", "线路", "节点"],
  ["大模型", "llm", "模型", "model", "claude"],
  ["翻译", "translate", "译名", "中文版"],
  ["限速", "速率", "频率", "间隔", "节奏", "请求上限"],
  ["角标", "水印", "watermark"],
  ["超分", "放大", "高清"],
  ["字幕", "中字", "subtitle"],
  ["女优", "演员", "actor"],
  ["厂商", "片商", "studio", "maker"],
  ["发行商", "厂牌", "label"],
  ["评分", "打分", "rating"],
  ["封面", "海报", "poster", "图片"],
  ["预告片", "trailer"],
  ["回收站", "删除", "清理", "trash"],
  ["压缩包", "rar", "winrar", "打包"],
  ["日志", "log"],
  ["定时", "cron", "计划"],
  ["并发", "同时", "线程"],
  ["手机", "局域网", "访问", "网段"],
  ["番号", "number"],
  ["归档", "整理", "archive"],
  ["地址", "网址", "域名", "url"],
  ["超时", "timeout"],
  ["浏览器", "browser", "solver", "cloudflare", "验证"],
];

/** 口语里带着、对查找没用的字. */
const FILLERS = ["设置", "在哪里", "在哪", "哪里", "怎么", "如何", "修改", "选项"];

/** 一段说明太长时只拿来匹配, 不参与排序. */
function entry(base: Omit<SettingEntry, "words">, extra: readonly string[] = []): SettingEntry {
  return {
    ...base,
    words: {
      label: foldText(base.label),
      near: foldText([...base.trail, ...extra].join(" ")),
      page: foldText(base.pageLabel),
      far: foldText(base.description),
    },
  };
}

function visible(schema: JSONSchemaObject | boolean | undefined): schema is JSONSchemaObject {
  return schema !== undefined && typeof schema !== "boolean" && !isHidden(schema);
}

export function buildSettingsIndex(
  groups: readonly ResolvedGroup[],
  texts: SettingsTexts,
  /** 「账号与密钥」里有自己一行的站点: 它们的凭据指到那一行. */
  accountSites: ReadonlySet<string>,
): SettingEntry[] {
  const out: SettingEntry[] = [];
  const pages = groups.flatMap((group) => group.pages);
  const accounts = pages.find((page) => page.id === "accounts");
  for (const page of pages) {
    const pageLabel = texts.page(page);
    const external: SettingsHitTarget | null = page.hidden
      ? { to: "/feeds/sources", search: { panel: "javlibrary" } }
      : null;
    out.push(
      entry(
        {
          id: `page:${page.id}`,
          pageId: page.id,
          pageLabel,
          label: pageLabel,
          trail: [],
          description: "",
          whole: true,
          target: external ?? { to: "/settings", search: { section: page.id } },
        },
        [texts.aliases(page.id)],
      ),
    );
    for (const block of page.blocks) {
      const blockLabel = texts.block(block);
      const at = (field?: string): SettingsHitTarget =>
        external ?? {
          to: "/settings",
          search: { section: page.id, block: block.anchor, ...(field ? { field } : {}) },
        };
      if (blockLabel !== pageLabel) {
        out.push(
          entry(
            {
              id: `block:${page.id}:${block.anchor}`,
              pageId: page.id,
              pageLabel,
              label: blockLabel,
              trail: [],
              description: texts.blockNote(block),
              target: at(),
            },
            [texts.aliases(block.anchor)],
          ),
        );
      }
      const walk = (props: JSONSchemaObject["properties"], prefix: string, trail: string[]) => {
        for (const [key, sub] of Object.entries(props ?? {})) {
          if (!visible(sub)) continue;
          const path = `${prefix}.${key}`;
          const { label, description } = texts.field(path, sub);
          const item = isObject(sub) && !isDict(sub) ? undefined : listItem(sub);
          // 列表型设置的可选值与子项写在 `$` 下, 都并到列表自己这一条 (界面上没有单独可跳的位置)
          const listWords = item
            ? [
                ...texts.options(`${path}.$`),
                ...Object.entries(item.properties ?? {}).flatMap(([name, child]) =>
                  visible(child)
                    ? [
                        texts.field(`${path}.$.${name}`, child).label,
                        ...texts.options(`${path}.$.${name}`),
                      ]
                    : [],
                ),
              ]
            : [];
          out.push(
            entry(
              {
                id: path,
                pageId: page.id,
                pageLabel,
                label,
                trail,
                description,
                target: at(path),
              },
              [path.replace(/[._]/g, " "), path, ...texts.options(path), ...listWords],
            ),
          );
          if (path === SITE_CONFIG_PATH) {
            out.push(
              ...siteEntries(
                sub,
                { page, pageLabel, texts, at },
                accounts ? { page: accounts, sites: accountSites } : null,
              ),
            );
          } else if (isObject(sub) && !isDict(sub)) {
            walk(sub.properties, path, [...trail, label]);
          }
        }
      };
      walk(block.schema.properties, block.section, blockLabel === pageLabel ? [] : [blockLabel]);
    }
  }
  return out;
}

/** 列表型设置的元素; 不是列表时为空. */
function listItem(schema: JSONSchemaObject): JSONSchemaObject | undefined {
  const list = schema.anyOf?.find((part) => typeof part === "object" && part.type === "array");
  const items = typeof list === "object" ? list.items : schema.items;
  return typeof items === "object" && !Array.isArray(items) ? items : undefined;
}

function siteEntries(
  schema: JSONSchemaObject,
  context: {
    page: ResolvedPage;
    pageLabel: string;
    texts: SettingsTexts;
    at: (field?: string) => SettingsHitTarget;
  },
  accounts: { page: ResolvedPage; sites: ReadonlySet<string> } | null,
): SettingEntry[] {
  if (!isDict(schema)) return [];
  const item = schema.additionalProperties;
  if (typeof item === "boolean" || !isObject(item)) return [];
  const { page, pageLabel, texts, at } = context;
  const fields = Object.entries(item.properties ?? {}).flatMap(([key, sub]) =>
    visible(sub) ? [{ key, sub, ...texts.field(`${SITE_CONFIG_PATH}.$.${key}`, sub) }] : [],
  );
  const out = fields.map(({ key, label, description }) =>
    entry(
      {
        id: `${SITE_CONFIG_PATH}.$.${key}`,
        pageId: page.id,
        pageLabel,
        label,
        trail: [texts.everySite],
        description,
        // 不替用户挑站点: 停在站点清单.
        target: at(SITE_CONFIG_PATH),
      },
      [key.replace(/_/g, " ")],
    ),
  );
  for (const site of Object.keys(schema["x-key-tags"] ?? {})) {
    const name = texts.site(site);
    const siteWords = foldText(`${name} ${site} ${site.replace(/_/g, " ")}`);
    out.push({
      ...entry({
        id: `${SITE_CONFIG_PATH}.${site}`,
        pageId: page.id,
        pageLabel,
        label: name,
        trail: [],
        description: texts.siteAll,
        target: at(`${SITE_CONFIG_PATH}.${site}`),
      }),
      siteWords,
    });
    const row = accounts?.sites.has(site) ? accounts : null;
    const inRow = new Set(row ? siteCredentialKeys(item, site) : []);
    for (const { key, sub, label, description } of fields) {
      if (!isVisibleForKey(sub, site)) continue;
      const path = `${SITE_CONFIG_PATH}.${site}.${key}`;
      const account = inRow.has(key) ? row : null;
      out.push({
        ...entry(
          {
            id: path,
            pageId: account ? account.page.id : page.id,
            pageLabel: account ? texts.page(account.page) : pageLabel,
            label,
            trail: [name],
            description,
            target: account
              ? { to: "/settings", search: { section: account.page.id, field: path } }
              : at(path),
          },
          [key.replace(/_/g, " ")],
        ),
        siteWords,
      });
    }
  }
  return out;
}

// ==================== 匹配 ====================

/** 拆成词: 空白隔开, 中西文相接处也断开 (「javdb密码」= javdb + 密码), 去掉「的」与口语用字. */
export function searchWords(query: string): string[] {
  const parts = foldText(query).match(/[a-z0-9][a-z0-9.+_-]*|[^\sa-z0-9]+/g) ?? [];
  const cleaned = parts.flatMap((part) => {
    let rest = part.replace(/^的|的$/g, "");
    for (const filler of FILLERS) {
      if (rest !== filler && rest.endsWith(filler)) rest = rest.slice(0, -filler.length);
    }
    return rest === "" || /^[\p{P}\p{S}]+$/u.test(rest) ? [] : [rest.replace(/的$/, "")];
  });
  // 「设置」「怎么」单独成词时, 还有别的词就不用它.
  const useful = cleaned.filter((word) => word !== "" && !FILLERS.includes(word));
  return useful.length > 0 ? useful : cleaned.filter((word) => word !== "");
}

function alternatives(word: string): string[] {
  return SYNONYMS.filter((group) => group.includes(word))
    .flat()
    .filter((other) => other !== word);
}

const SCORES = { exact: 100, start: 60, label: 40, site: 40, near: 12, page: 6, far: 4 } as const;
/** 靠同义词对上的打折. */
const SYNONYM_WEIGHT = 0.4;

function wordScore(item: SettingEntry, word: string): number {
  const { label, near, page, far } = item.words;
  if (label === word) return SCORES.exact;
  if (label.startsWith(word)) return SCORES.start;
  if (label.includes(word)) return SCORES.label;
  if (near.includes(word)) return SCORES.near;
  if (page.includes(word)) return SCORES.page;
  if (far.includes(word)) return SCORES.far;
  return 0;
}

function score(item: SettingEntry, words: readonly { word: string; others: string[] }[]): number {
  let total = 0;
  let siteHit = false;
  let own = false;
  for (const { word, others } of words) {
    if (item.siteWords?.includes(word)) {
      siteHit = true;
      own = true;
      total += SCORES.site;
      continue;
    }
    // 页名、说明里带着这个词 (「账号与密钥」页的每一项) 不如名称对上同义词.
    const best = Math.max(
      wordScore(item, word),
      ...others.map((other) => wordScore(item, other) * SYNONYM_WEIGHT),
    );
    if (best === 0) return 0;
    if (best !== SCORES.page || foldText(item.description).includes(word)) own = true;
    total += best;
  }
  if (item.siteWords !== undefined && !siteHit) return 0;
  // 只对上页名的不算: 搜「密钥」不该把「账号与密钥」页的每一项都列出来.
  if (!own) return 0;
  // 站点名整个打对时, 站点自己排在它的各项前面.
  if (siteHit && item.trail.length === 0) total += SCORES.site;
  return total;
}

export interface SettingsHitGroup {
  pageId: string;
  pageLabel: string;
  hits: SettingEntry[];
}

/** 命中的设置, 按最相关排序. */
export function searchSettings(index: readonly SettingEntry[], query: string): SettingEntry[] {
  const words = searchWords(query).map((word) => ({ word, others: alternatives(word) }));
  if (words.length === 0) return [];
  return index
    .map((item, order) => ({ item, order, points: score(item, words) }))
    .filter((hit) => hit.points > 0)
    .sort((a, b) => b.points - a.points || a.order - b.order)
    .map((hit) => hit.item);
}

/** 按页分组, 组的先后跟最相关的那一项走. */
export function groupHits(hits: readonly SettingEntry[]): SettingsHitGroup[] {
  const groups = new Map<string, SettingsHitGroup>();
  for (const hit of hits) {
    const group = groups.get(hit.pageId);
    if (group) group.hits.push(hit);
    else groups.set(hit.pageId, { pageId: hit.pageId, pageLabel: hit.pageLabel, hits: [hit] });
  }
  return [...groups.values()];
}
