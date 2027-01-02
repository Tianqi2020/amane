import { Alert, Center, Loader, Stack, Text } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { DiffSection } from "@/components/javlibrary-sync/diff-section";
import { JavlibrarySyncCard } from "@/components/javlibrary-sync/javlibrary-sync-card";
import { resolveSchema } from "@/components/schema-form/schema";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { resolveSettingsLayout } from "@/components/settings-layout/resolve";
import { useConfig, useConfigSchema, useUpdateConfig } from "@/hooks/use-config";
import { extractErrorMessage, extractFieldErrors } from "@/lib/api-error";

/** 设置页登记表里这一节所在的页 id (同时是 section 名). */
export const JAVLIBRARY_SYNC_PAGE_ID = "javlibrary_sync";

/**
 * 「订阅源」页「JavLibrary 同步」抽屉的内容: 顶部面板 (总开关、立即同步、状态) 与差异列表,
 * 下面是 `javlibrary_sync` 这一节的设置字段.
 * 字段块直接取设置页登记表 (settings-layout) 解析出的同一页, 用同一个 SchemaForm 与保存接口,
 * 所以字段、说明文字与「高级」分组和以前在设置页里完全一样; 只是不再占设置页的位置.
 */
export function JavlibrarySyncPanel() {
  const { t } = useTranslation("settings");
  const { data: schema, isLoading: schemaLoading, error: schemaError } = useConfigSchema();
  const { data: values, isLoading: valuesLoading, error: valuesError } = useConfig();
  const save = useUpdateConfig();

  const blocks = useMemo(() => {
    if (!schema) return [];
    const layout = resolveSettingsLayout(resolveSchema(schema, schema));
    const page = layout
      .flatMap((group) => group.pages)
      .find((item) => item.id === JAVLIBRARY_SYNC_PAGE_ID);
    return page?.blocks ?? [];
  }, [schema]);

  // 保存被拒 (422) 时后端逐字段给的说明, 同设置页.
  const serverErrors = useMemo(() => {
    const out: Record<string, string> = {};
    for (const item of extractFieldErrors(save.error)) {
      if (item.field_path && !(item.field_path in out)) out[item.field_path] = item.message;
    }
    return out;
  }, [save.error]);

  const error = schemaError ?? valuesError;
  return (
    <Stack gap="md">
      <Text size="sm" c="dimmed">
        {t("sections.javlibrary_sync")}
      </Text>
      <JavlibrarySyncCard />
      <DiffSection />
      {(schemaLoading || valuesLoading) && (
        <Center py="md">
          <Loader size="sm" />
        </Center>
      )}
      {error && (
        <Alert icon={<IconAlertCircle size={18} />} color="red" variant="light">
          {extractErrorMessage(error, t("config.loadError"))}
        </Alert>
      )}
      {!error &&
        values &&
        blocks.map((block) => (
          <SchemaForm
            key={block.key}
            schema={block.schema}
            prefix={block.section}
            values={(values as Record<string, Record<string, unknown>>)[block.section] ?? {}}
            i18nPrefix="settings:fields"
            actionsPlacement="inline"
            onSave={(patch) => save.mutate({ body: { [block.section]: patch } })}
            saving={save.isPending}
            serverErrors={serverErrors}
            deepPatch
            advancedKeys={block.advanced}
            advancedLabel={t("layout.advanced")}
          />
        ))}
    </Stack>
  );
}
