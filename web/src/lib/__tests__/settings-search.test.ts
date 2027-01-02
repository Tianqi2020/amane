import { describe, expect, it } from "vitest";

import * as schemas from "@/client/schemas.gen";
import { type JSONSchemaObject, resolveSchema } from "@/components/schema-form/schema";
import { findSettingsTarget, resolveSettingsLayout } from "@/components/settings-layout/resolve";
import {
  buildSettingsIndex,
  groupHits,
  searchSettings,
  searchWords,
  type SettingEntry,
  type SettingsTexts,
} from "@/components/settings-layout/settings-search";
import zh from "@/i18n/locales/zh-CN/settings.json";

/** (fork) 设置搜索与旧地址: 都用生成的真实 schema 与中文文案, 登记表或文案改坏时直接报出来. */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function asSchema(value: unknown): JSONSchemaObject {
  if (!isRecord(value)) throw new Error("不是 schema 对象");
  // 生成的 schema 常量与 JSONSchemaObject 结构一致, 只是带 readonly; 在这里统一收窄一次.
  return value as JSONSchemaObject;
}

const root = asSchema({
  components: {
    schemas: Object.fromEntries(
      Object.entries(schemas).map(([name, schema]) => [name.replace(/Schema$/, ""), schema]),
    ),
  },
});
const layout = resolveSettingsLayout(resolveSchema(asSchema(schemas.HotSettingsSchema), root));

function zhText(key: string): unknown {
  return key.split(".").reduce<unknown>((at, part) => (isRecord(at) ? at[part] : undefined), zh);
}
const text = (key: string, fallback: string): string => {
  const value = zhText(key);
  return typeof value === "string" ? value : fallback;
};

const texts: SettingsTexts = {
  page: (page) => text(`layout.pages.${page.id}`, page.id),
  block: (block) =>
    block.title
      ? text(`layout.blocks.${block.title}`, block.title)
      : text(`tabs.${block.section}`, block.section),
  aliases: (id) => text(`layout.aliases.${id}`, ""),
  blockNote: () => "",
  field: (path) => ({
    label: text(`fields.${path}.label`, path),
    description: text(`fields.${path}.description`, ""),
  }),
  options: (path) => {
    const options = zhText(`fields.${path}.options`);
    return isRecord(options)
      ? Object.values(options).filter((value) => typeof value === "string")
      : [];
  },
  site: (key) => text(`fields.scraping.site_config.options.${key}`, key),
  everySite: "每个站点",
  siteAll: "这个站的全部设置",
};
const index = buildSettingsIndex(layout, texts, new Set(["tmdb", "javdb", "javlibrary"]));
const where = (hit: SettingEntry | undefined) =>
  hit?.target.to === "/settings" ? hit.target.search : hit?.target;

describe("设置搜索", () => {
  it.each<[string, Record<string, unknown>]>([
    // 用户找不到过的那一项: 站点名 + 别的叫法, 中间有没有空格都行, 全角也行.
    ["tmdb token", { section: "accounts", field: "scraping.site_config.tmdb.api_token" }],
    ["TMDB密钥", { section: "accounts", field: "scraping.site_config.tmdb.api_token" }],
    ["ｔｍｄｂ 令牌", { section: "accounts", field: "scraping.site_config.tmdb.api_token" }],
    ["javdb的cookie", { section: "accounts", field: "scraping.site_config.javdb.cookie" }],
    // 没有自己一行的站: 指到「站点」页.
    [
      "minnano cookie",
      { section: "sites", block: "sites", field: "scraping.site_config.minnano.cookie" },
    ],
    // 只写站点名: 先给这个站的全部设置.
    ["javbus", { section: "sites", block: "sites", field: "scraping.site_config.javbus" }],
    // 不带站点名: 停在站点清单, 不替用户挑一个站.
    ["浏览器策略", { section: "sites", block: "sites", field: "scraping.site_config" }],
    ["网段", { section: "ui", block: "access" }],
    ["插件", { section: "plugins" }],
    // 只出现在列表型设置的选项里.
    ["ffmpeg", { section: "dependencies", field: "dependencies.auto_update" }],
  ])("「%s」的第一条指到对的位置", (query, expected) => {
    expect(where(searchSettings(index, query)[0])).toMatchObject(expected);
  });

  it.each<[string, string]>([
    ["任务、文件监控与核对", "tasks"],
    ["网站与网络", "sites"],
    ["网站与网络", "network"],
    ["连接与网络", "accounts"],
    ["打码还原", "names"],
    ["片库显示", "ui"],
    ["JavLibrary 同步", "javlibrary_sync"],
  ])("旧页名「%s」还能找到 %s", (query, page) => {
    expect(searchSettings(index, query).map((hit) => hit.pageId)).toContain(page);
  });

  it("JavLibrary 同步的设置在「订阅源」页, 结果指到那里", () => {
    const hit = searchSettings(index, "JavLibrary 同步")[0];
    expect(hit?.target).toEqual({ to: "/feeds/sources", search: { panel: "javlibrary" } });
  });

  it("不带站点名时, 站点的同一项只列一次", () => {
    const hits = searchSettings(index, "cookie").filter((hit) => hit.id.endsWith(".cookie"));
    expect(hits.map((hit) => hit.id)).toEqual(["scraping.site_config.$.cookie"]);
  });

  it("每个词都要对上", () => {
    expect(searchSettings(index, "tmdb 不存在的词")).toEqual([]);
  });

  it.each(["", "   ", "，。", "的"])("「%s」没有可查的内容时不给结果", (query) => {
    expect(searchSettings(index, query)).toEqual([]);
  });

  it.each<[string, string[]]>([
    ["javdb密码", ["javdb", "密码"]],
    ["代理设置", ["代理"]],
    ["怎么设置水印", ["怎么设置水印"]],
    ["设置", ["设置"]],
    ["115 登录", ["115", "登录"]],
  ])("拆词「%s」", (query, words) => {
    expect(searchWords(query)).toEqual(words);
  });

  it("分组保留每一条, 组的先后跟最相关的一条走", () => {
    const hits = searchSettings(index, "代理");
    const groups = groupHits(hits);
    expect(groups.flatMap((group) => group.hits)).toHaveLength(hits.length);
    expect(groups[0]?.pageId).toBe(hits[0]?.pageId);
  });

  it("设置页的每一条都指到真有的页与块", () => {
    for (const entry of index) {
      if (entry.target.to !== "/settings") continue;
      const { section, block } = entry.target.search;
      const target = findSettingsTarget(layout, section, block);
      expect(target?.page.id, entry.id).toBe(section);
      if (block) expect(target?.anchor, entry.id).toBe(block);
    }
  });

  it("页名、块名与别名都有中文, 别名对得上现有的页或块", () => {
    const pages = layout.flatMap((group) => group.pages);
    const known = new Set<string>();
    for (const page of pages) {
      known.add(page.id);
      expect(typeof zhText(`layout.pages.${page.id}`), page.id).toBe("string");
      for (const block of page.blocks) {
        known.add(block.anchor);
        const key = block.title ? `layout.blocks.${block.title}` : `tabs.${block.section}`;
        expect(typeof zhText(key), key).toBe("string");
      }
    }
    expect(Object.keys(zh.layout.aliases).filter((id) => !known.has(id))).toEqual([]);
  });
});

describe("旧设置地址", () => {
  it.each<[string, string | undefined, string, string | null]>([
    ["scraping", undefined, "sources", null],
    ["connections", undefined, "accounts", null],
    ["r18", undefined, "sites", "r18"],
    ["art", undefined, "images", "watermark"],
    ["library_view", undefined, "ui", "completeness"],
    ["unmask", undefined, "names", "unmask"],
    ["agent", undefined, "llm", "agent"],
    ["discard", undefined, "cleanup", "discard"],
    ["legacy_cleanup", undefined, "cleanup", "legacy_cleanup"],
    ["semantic", undefined, "llm", "semantic"],
    // 块搬到了别的页: 跟着块走.
    ["sites", "network", "network", "network"],
    ["sites", "proxyExits", "network", "proxyExits"],
    ["ui", "series_shelf", "series", "series_shelf"],
    ["media_server", "nope", "media_server", null],
    // 藏起来的页与不认识的地址回到第一页.
    ["javlibrary_sync", undefined, "accounts", null],
    ["no-such", undefined, "accounts", null],
  ])("section=%s block=%s → %s #%s", (section, block, page, anchor) => {
    const target = findSettingsTarget(layout, section, block);
    expect([target?.page.id, target?.anchor]).toEqual([page, anchor]);
  });

  it("在别处决定显不显示的项 (claude 的位置) 在自己的块里照常显示", () => {
    const block = layout
      .flatMap((group) => group.pages)
      .flatMap((page) => page.blocks)
      .find((item) => item.anchor === "claudeCli");
    const field = block?.schema.properties?.cli_path;
    expect(typeof field === "object" ? field["x-visible-when"] : "缺").toBeUndefined();
  });
});
