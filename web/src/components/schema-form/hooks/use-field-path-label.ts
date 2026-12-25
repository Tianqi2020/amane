/** (fork) 设置项路径的显示名: 每一级字段用它的 i18n 标签 (缺的用 schema 标题 / 字段名), 字典的键原样. */
import { useTranslation } from "react-i18next";
import { getEffectiveType, isDict } from "../schema/guards";
import type { JSONSchemaObject } from "../schema/types";

export function useFieldPathLabel(schema: JSONSchemaObject, prefix: string, i18nPrefix: string) {
  const [ns, keyPath = ""] = i18nPrefix.split(":");
  const { t, i18n } = useTranslation(ns as never);
  return (path: string[]): string => {
    let node: JSONSchemaObject | undefined = schema;
    let i18nPath = [keyPath, prefix].filter(Boolean).join(".");
    const names: string[] = [];
    for (const key of path) {
      if (node !== undefined && isDict(node)) {
        names.push(key);
        node = node.additionalProperties as JSONSchemaObject;
      } else {
        const child: JSONSchemaObject | boolean | undefined = node?.properties?.[key];
        node = typeof child === "object" ? child : undefined;
        i18nPath = `${i18nPath}.${key}`;
        const label = `${i18nPath}.label`;
        names.push(
          i18n.exists?.(label, { ns: ns as never }) ? t(label as never) : (node?.title ?? key),
        );
      }
      if (node !== undefined) node = getEffectiveType(node);
    }
    return names.join(" › ");
  };
}
