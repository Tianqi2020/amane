/**
 * (fork) 账号站 (javdb) 的其他账号: 主账号那一行里添加, 每个账号自己一行里改和删. 见后端 `SiteConfig.accounts`.
 * 每次刮削用一个账号, 整次刮削用它自己的 Cookie、出口和限速.
 */
import { Button, Group, Stack, Text, TextInput } from "@mantine/core";
import { IconPlus, IconTrash } from "@tabler/icons-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { isObject, isVisibleForKey, type JSONSchemaObject } from "@/components/schema-form/schema";
import { toneColor } from "@/lib/ui-colors";
import { isRecord } from "@/lib/utils";
import { SITE_CONFIG_PATH } from "./site-credential-keys";
import { PREFIX, scopedErrors, siteEntrySchema, type SiteFormProps } from "./site-form";

const ACCOUNT_FIELDS = [
  "enabled",
  "exits",
  "login_username",
  "login_password",
  "cookie",
  "hourly_limit",
  "daily_limit",
] as const;

/** 与后端 `validate_account_names` 一致. */
const NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{0,31}$/;

/** 一个其他账号的字段; 这个站不能加其他账号时返回 null. */
export function siteAccountSchema(root: JSONSchemaObject, site: string): JSONSchemaObject | null {
  const accounts = siteEntrySchema(root)?.properties?.accounts;
  if (accounts === undefined || typeof accounts === "boolean" || !isVisibleForKey(accounts, site))
    return null;
  const entry = "additionalProperties" in accounts ? accounts.additionalProperties : undefined;
  if (typeof entry !== "object" || entry === null || !isObject(entry)) return null;
  const properties: NonNullable<JSONSchemaObject["properties"]> = {};
  for (const key of ACCOUNT_FIELDS) {
    const field = entry.properties?.[key];
    if (field !== undefined) properties[key] = field;
  }
  return { ...entry, properties } as JSONSchemaObject;
}

function accountsOf(values: Record<string, unknown>, site: string): Record<string, unknown> {
  const configs = values.site_config;
  const entry = isRecord(configs) ? configs[site] : undefined;
  return isRecord(entry) && isRecord(entry.accounts) ? entry.accounts : {};
}

/** 主账号那一行: 添加另一个账号. 加好后它在上面的表里单独占一行, 到那一行填账号、登录. */
export function AddSiteAccount({ site, values, onSave, saving }: SiteFormProps) {
  const { t } = useTranslation("settings");
  const [name, setName] = useState("");
  const trimmed = name.trim();
  const problem =
    trimmed === ""
      ? null
      : !NAME_PATTERN.test(trimmed)
        ? t("siteAccounts.badName")
        : trimmed in accountsOf(values, site)
          ? t("siteAccounts.duplicate")
          : null;
  const add = () => {
    if (trimmed === "" || problem !== null) return;
    onSave("scraping", {
      site_config: { [site]: { accounts: { [trimmed]: { exits: ["direct"] } } } },
    });
    setName("");
  };
  return (
    <Stack gap={4} data-testid={`site-accounts-${site}`}>
      <Text size="sm" fw={500}>
        {t("siteAccounts.title")}
      </Text>
      <Text size="xs" c="dimmed">
        {t("siteAccounts.hint")}
      </Text>
      <Group gap="xs" align="flex-start">
        <TextInput
          size="xs"
          w={200}
          aria-label={t("siteAccounts.name")}
          placeholder={t("siteAccounts.name")}
          value={name}
          error={problem}
          onChange={(event) => setName(event.currentTarget.value)}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
            event.preventDefault();
            add();
          }}
        />
        <Button
          size="xs"
          variant="default"
          leftSection={<IconPlus size={14} />}
          disabled={trimmed === "" || problem !== null}
          loading={saving}
          onClick={add}
        >
          {t("siteAccounts.add")}
        </Button>
      </Group>
    </Stack>
  );
}

/** 其他账号自己那一行的表单与删除按钮. 删除会清掉它的 Cookie 和密码, 后端要求确认, 设置页会弹窗. */
export function SiteAccountForm({
  root,
  site,
  account,
  values,
  onSave,
  saving,
  serverErrors,
  savedAt,
}: SiteFormProps & { account: string }) {
  const { t } = useTranslation("settings");
  const schema = useMemo(() => siteAccountSchema(root, site), [root, site]);
  const entry = accountsOf(values, site)[account];
  const current = useMemo(() => (isRecord(entry) ? entry : {}), [entry]);
  const path = `${SITE_CONFIG_PATH}.${site}.accounts.${account}`;
  const errors = useMemo(() => scopedErrors(serverErrors, path), [serverErrors, path]);
  if (schema === null || !isRecord(entry)) return null;
  const save = (patch: Record<string, unknown> | null) =>
    onSave("scraping", { site_config: { [site]: { accounts: { [account]: patch } } } });
  return (
    <Stack gap="xs" align="stretch">
      <SchemaForm
        schema={schema}
        prefix={PREFIX}
        settingPath={path}
        values={current}
        i18nPrefix={`settings:fields.${SITE_CONFIG_PATH}.$.accounts`}
        onSave={save}
        saving={saving}
        serverErrors={errors}
        savedAt={savedAt}
        deepPatch
      />
      <Group>
        <Button
          size="compact-xs"
          variant="subtle"
          color={toneColor("danger")}
          leftSection={<IconTrash size={14} />}
          loading={saving}
          onClick={() => save(null)}
        >
          {t("siteAccounts.remove")}
        </Button>
      </Group>
    </Stack>
  );
}
