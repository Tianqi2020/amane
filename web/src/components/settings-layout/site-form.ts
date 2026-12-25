/** (fork) 只取 `scraping.site_config.<站点>` 几项来改的表单共用的部分 (site-credentials-form.tsx、site-accounts.tsx). */
import {
  isDict,
  isObject,
  type JSONSchemaObject,
  type ObjectJSONSchema,
} from "@/components/schema-form/schema";

/** 表单内部的字段前缀: 与站点设置共用 `site_config.$` 的文案. */
export const PREFIX = "$";

export interface SiteFormProps {
  root: JSONSchemaObject;
  site: string;
  /** `scraping` 这一段的当前值. */
  values: Record<string, unknown>;
  /** `onSaved` 只在这次提交存成功后调用. */
  onSave: (section: string, patch: Record<string, unknown>, onSaved?: () => void) => void;
  saving: boolean;
  serverErrors: Record<string, string>;
}

/** 一个站的设置 (`site_config` 的条目) 的 schema. */
export function siteEntrySchema(root: JSONSchemaObject): ObjectJSONSchema | null {
  const scraping = root.properties?.scraping;
  if (scraping === undefined || typeof scraping === "boolean" || !isObject(scraping)) return null;
  const sites = scraping.properties?.site_config;
  if (sites === undefined || typeof sites === "boolean" || !isDict(sites)) return null;
  const entry = sites.additionalProperties;
  return typeof entry === "boolean" || !isObject(entry) ? null : entry;
}

/** `path` 下面的逐字段错误, 换成表单内部的字段名. */
export function scopedErrors(
  serverErrors: Record<string, string>,
  path: string,
): Record<string, string> {
  return Object.fromEntries(
    Object.entries(serverErrors)
      .filter(([field]) => field.startsWith(`${path}.`))
      .map(([field, message]) => [`${PREFIX}.${field.slice(path.length + 1)}`, message]),
  );
}
