/**
 * (fork) 一个站的登录信息与密钥: `scraping.site_config.<站点>` 的几项. 「站点」页有该站的全部设置, 这里只取凭据和它绑定的地址
 * (改地址而不重填凭据会被后端拒绝, 所以放在一起). 保存只提交改了的项, 其余设置不动.
 */
import { useMemo } from "react";
import { SchemaForm } from "@/components/schema-form/schema-form";
import {
  isDict,
  isHidden,
  isObject,
  isVisibleForKey,
  type JSONSchemaObject,
  type ObjectJSONSchema,
} from "@/components/schema-form/schema";
import { isRecord } from "@/lib/utils";

const CREDENTIAL_FIELDS = [
  "api_token",
  "api_user",
  "login_username",
  "login_password",
  "cookie",
  "base_url",
] as const;

/** 这个站用得上的凭据字段, 按显示顺序. 用密钥访问的站不列 Cookie, 要填去「站点」页. */
export function siteCredentialKeys(entry: ObjectJSONSchema, site: string): string[] {
  const usable = CREDENTIAL_FIELDS.filter((key) => {
    const field = entry.properties?.[key];
    return (
      field !== undefined &&
      typeof field !== "boolean" &&
      !isHidden(field) &&
      isVisibleForKey(field, site)
    );
  });
  return usable.includes("api_token") ? usable.filter((key) => key !== "cookie") : usable;
}

/** 表单内部的字段前缀: 与站点设置共用 `site_config.$` 的文案. */
const PREFIX = "$";
export const SITE_CONFIG_PATH = "scraping.site_config";

/** 这个站用得上的凭据字段; 没有凭据的站返回 null. */
export function siteCredentialSchema(
  root: JSONSchemaObject,
  site: string,
): JSONSchemaObject | null {
  const scraping = root.properties?.scraping;
  if (scraping === undefined || typeof scraping === "boolean" || !isObject(scraping)) return null;
  const sites = scraping.properties?.site_config;
  if (sites === undefined || typeof sites === "boolean" || !isDict(sites)) return null;
  const entry = sites.additionalProperties;
  if (typeof entry === "boolean" || !isObject(entry)) return null;
  const properties: NonNullable<JSONSchemaObject["properties"]> = {};
  const keys = siteCredentialKeys(entry, site);
  for (const key of keys) {
    const field = entry.properties?.[key];
    if (field !== undefined) properties[key] = field;
  }
  return keys.some((key) => key !== "base_url")
    ? ({ ...entry, properties } as JSONSchemaObject)
    : null;
}

export function SiteCredentialsForm({
  root,
  site,
  values,
  onSave,
  saving,
  serverErrors,
  savedAt,
}: {
  root: JSONSchemaObject;
  site: string;
  /** `scraping` 这一段的当前值. */
  values: Record<string, unknown>;
  onSave: (section: string, patch: Record<string, unknown>) => void;
  saving: boolean;
  serverErrors: Record<string, string>;
  savedAt?: number;
}) {
  const schema = useMemo(() => siteCredentialSchema(root, site), [root, site]);
  const configs = values.site_config;
  const entry = isRecord(configs) ? configs[site] : undefined;
  const path = `${SITE_CONFIG_PATH}.${site}`;
  const errors = useMemo(
    () =>
      Object.fromEntries(
        Object.entries(serverErrors)
          .filter(([field]) => field.startsWith(`${path}.`))
          .map(([field, message]) => [`${PREFIX}.${field.slice(path.length + 1)}`, message]),
      ),
    [serverErrors, path],
  );
  const current = useMemo(() => (isRecord(entry) ? entry : {}), [entry]);
  if (schema === null) return null;
  return (
    <SchemaForm
      schema={schema}
      prefix={PREFIX}
      settingPath={path}
      values={current}
      i18nPrefix={`settings:fields.${SITE_CONFIG_PATH}`}
      onSave={(patch) => onSave("scraping", { site_config: { [site]: patch } })}
      saving={saving}
      serverErrors={errors}
      savedAt={savedAt}
    />
  );
}
