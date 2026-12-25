// (fork) 修改记录里的设置路径、表名、列名、状态码换成界面上的叫法; 没登记的显示通用说法.
// 键都是运行时拼的, i18next 的字面量键类型管不到, 经 as never 传.
import { useTranslation } from "react-i18next";
import { isRecord } from "@/lib/utils";

/** 这些列存的是代号 (数据库里是大写的枚举名); 别的列原样显示. */
const CODE_COLUMNS = new Set(
  (
    "action automation choice content_type entity field gender ingest kind kind_source link_mode " +
    "mosaic move_mode origin resolution series_kind source status stereo_format target_lang " +
    "task_type type verdict"
  ).split(" "),
);
const CONFIG_PREFIX = "改设置: ";

const child = (node: unknown, key: string): unknown => (isRecord(node) ? node[key] : undefined);
const labelOf = (node: unknown): string | null => {
  const label = child(node, "label");
  return typeof label === "string" ? label : null;
};

export function useRecordNames() {
  const { t: translate, i18n } = useTranslation("undo");
  const t = translate as unknown as (key: string) => string;
  const named = (key: string, fallback: string) =>
    i18n.exists(`undo:${key}` as never) ? t(key) : t(fallback);

  const table = (name: string) => named(`tables.${name}`, "otherTable");
  const column = (name: string) => named(`columns.${name}`, "otherColumn");
  const value = (of: string, raw: string | null | undefined) => {
    if (raw == null) return t("undo:emptyValue");
    if (!CODE_COLUMNS.has(of) || !/^[A-Z][A-Z0-9_]*$/.test(raw)) return raw;
    return named(`values.${raw}`, "otherValue");
  };
  /** 说明文字里夹着的列名、表名; 「」里的是资料本身 (别名等), 不动. */
  const reason = (text: string) =>
    text.replace(/(「[^」]*」)|[A-Za-z0-9_]+/g, (word: string, quoted?: string) => {
      if (quoted !== undefined) return quoted;
      if (i18n.exists(`undo:columns.${word}` as never)) return t(`columns.${word}`);
      return i18n.exists(`undo:tables.${word}` as never) ? t(`tables.${word}`) : word;
    });

  /** 设置路径 → 设置页的标题链; `options` 是这一项各取值的叫法. 认不出返回 null. */
  const setting = (path: string): { name: string; options: unknown } | null => {
    const bundle: unknown = i18n.getResourceBundle(i18n.resolvedLanguage ?? "zh-CN", "settings");
    const [section = "", ...rest] = path.split(".");
    let node = child(child(bundle, "fields"), section);
    const title = child(child(bundle, "tabs"), section);
    const names = [typeof title === "string" ? title : labelOf(node)];
    for (const part of rest) {
      const own = part === "options" ? undefined : child(node, part);
      const option = child(child(node, "options"), part);
      if (isRecord(own)) {
        node = own;
        names.push(labelOf(node));
      } else if (child(node, "$") !== undefined) {
        // 字典的一条: 站点用它的叫法, 用户起的名字原样
        names.push(typeof option === "string" ? option : part);
        node = child(node, "$");
      } else if (typeof option === "string") {
        names.push(option);
        node = undefined;
      } else {
        return null;
      }
    }
    if (names.some((name) => name === null)) return null;
    return { name: names.join(" › "), options: child(node, "options") };
  };

  const settingValues = (text: string, options: unknown) =>
    text.replace(/"([^"]*)"|\b(true|false|null)\b/g, (all: string, quoted?: string) => {
      if (quoted === undefined) return all === "null" ? t("undo:emptyValue") : t(`bool.${all}`);
      const option = child(options, quoted);
      if (typeof option === "string") return option;
      return /^[a-z0-9]+(_[a-z0-9]+)+$/.test(quoted) ? t("undo:otherValue") : all;
    });

  /** 一段「设置路径 + 说明」; 不是这个样子的 (值里带分号、总项数) 原样. */
  const settingLine = (line: string) => {
    const found = /^([A-Za-z_][\w-]*(?:\.[\w-]+)*)([ :…][\s\S]*|…?)$/.exec(line);
    if (found === null) return line;
    const [, path = "", after = ""] = found;
    const hit = setting(path);
    if (hit === null) return path.includes(".") ? t("undo:otherSetting") + after : line;
    return hit.name + settingValues(after, hit.options);
  };

  const title = (item: { kind: string; title: string }) =>
    item.kind === "config_change" && item.title.startsWith(CONFIG_PREFIX)
      ? CONFIG_PREFIX +
        item.title.slice(CONFIG_PREFIX.length).split("; ").map(settingLine).join("; ")
      : item.title;

  return { table, column, value, reason, title, settingLine };
}
