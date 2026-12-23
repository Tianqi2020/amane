/** (fork) 设置搜索的索引: 设置页的搜索框与顶栏搜索共用. */
import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { type JSONSchemaObject, resolveSchema } from "@/components/schema-form/schema";
import { useConfigSchema } from "@/hooks/use-config";
import { useConnections } from "@/hooks/use-connections";
import { resolveSettingsLayout } from "./resolve";
import { buildSettingsIndex, type SettingEntry, type SettingsTexts } from "./settings-search";
import { SITE_CONFIG_PATH } from "./site-credentials-form";

export function useSettingsTexts(): SettingsTexts {
  const { t, i18n } = useTranslation("settings");
  return useMemo(() => {
    // 页 / 块 / 字段都是动态键 (动态表单例外); 没有文案时用给的缺省值, 不报缺失.
    const text = (key: string, fallback: string): string =>
      i18n.exists(key, { ns: "settings" }) ? String(t(key as never)) : fallback;
    return {
      page: (page) => text(`layout.pages.${page.id}`, text(`tabs.${page.id}`, page.id)),
      block: (block) =>
        block.title
          ? text(`layout.blocks.${block.title}`, block.title)
          : text(`tabs.${block.section}`, block.section),
      aliases: (id) => text(`layout.aliases.${id}`, ""),
      blockNote: (block) =>
        block.title
          ? text(`layout.blockNotes.${block.title}`, "")
          : block.primary
            ? text(`sections.${block.section}`, "")
            : "",
      field: (path, schema) => ({
        label: text(`fields.${path}.label`, schema.title ?? path),
        description: text(`fields.${path}.description`, schema.description ?? ""),
      }),
      options: (path) => {
        const key = `fields.${path}.options`;
        if (!i18n.exists(key, { ns: "settings" })) return [];
        const options: unknown = t(key as never, { returnObjects: true } as never);
        return typeof options === "object" && options !== null
          ? Object.values(options).filter((value) => typeof value === "string")
          : [];
      },
      site: (key) => text(`fields.${SITE_CONFIG_PATH}.options.${key}`, key),
      everySite: t("search.everySite"),
      siteAll: t("search.siteAll"),
    };
  }, [t, i18n]);
}

const EMPTY: SettingEntry[] = [];

/** `enabled` 为假时不取 schema (顶栏搜索没打开时). */
export function useSettingsIndex({ enabled = true }: { enabled?: boolean } = {}): SettingEntry[] {
  const { data: schema } = useConfigSchema({ enabled });
  const { data: connections } = useConnections();
  const texts = useSettingsTexts();
  const names = connections?.items.map((item) => item.name).join(" ") ?? "";
  return useMemo(() => {
    if (!schema || !enabled) return EMPTY;
    const root: JSONSchemaObject = resolveSchema(schema, schema);
    return buildSettingsIndex(resolveSettingsLayout(root), texts, new Set(names.split(" ")));
  }, [schema, enabled, texts, names]);
}
