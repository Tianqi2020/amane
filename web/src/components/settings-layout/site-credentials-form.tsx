/**
 * (fork) 一个站的登录信息与密钥: `scraping.site_config.<站点>` 的几项. 「站点」页有该站的全部设置, 这里只取凭据和它绑定的地址
 * (改地址而不重填凭据会被后端拒绝, 所以放在一起). 保存只提交改了的项, 其余设置不动.
 */
import { useMemo } from "react";
import { SchemaForm } from "@/components/schema-form/schema-form";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import { isRecord } from "@/lib/utils";
import { SITE_CONFIG_PATH, siteCredentialKeys } from "./site-credential-keys";
import { PREFIX, scopedErrors, siteEntrySchema, type SiteFormProps } from "./site-form";

/** 这个站用得上的凭据字段; 没有凭据的站返回 null. */
export function siteCredentialSchema(
  root: JSONSchemaObject,
  site: string,
): JSONSchemaObject | null {
  const entry = siteEntrySchema(root);
  if (entry === null) return null;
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
}: SiteFormProps) {
  const schema = useMemo(() => siteCredentialSchema(root, site), [root, site]);
  const configs = values.site_config;
  const entry = isRecord(configs) ? configs[site] : undefined;
  const path = `${SITE_CONFIG_PATH}.${site}`;
  const errors = useMemo(() => scopedErrors(serverErrors, path), [serverErrors, path]);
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
      deepPatch
    />
  );
}
