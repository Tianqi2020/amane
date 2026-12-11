import {
  Alert,
  Anchor,
  Box,
  Button,
  Center,
  Code,
  Group,
  Loader,
  Modal,
  NavLink,
  Paper,
  Select,
  Stack,
  Text,
  Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertCircle } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { provenanceSummaryOptions } from "@/client/@tanstack/react-query.gen";
import { listTasks } from "@/client/sdk.gen";
import type { ProvenanceSummaryResponse } from "@/client/types.gen";
import {
  AffectedFilmsCard,
  type AffectedFocus,
  useStageLabels,
} from "@/components/provenance/affected-films-card";
import {
  isDict,
  isHidden,
  type JSONSchemaObject,
  resolveSchema,
} from "@/components/schema-form/schema";
import { LlmServiceCard } from "@/components/llm-service/llm-service-card";
import { DiscardMovieNfoCard } from "@/components/metadata/discard-movie-nfo-card";
import { TestModeCard } from "@/components/test-mode/test-mode-card";
import { SchemaForm } from "@/components/schema-form/schema-form";
import { useConfig, useConfigSchema, useUpdateConfig } from "@/hooks/use-config";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { extractErrorMessage, extractFieldErrors } from "@/lib/api-error";

/** 请求体保留键: 用户已确认这些地址改了之后, 已保存的凭据照旧发往新地址 (后端 `config/secrets.py::CONFIRM_KEY`). */
const CONFIRM_REBIND_KEY = "_confirm_rebind";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * 本次补丁里改了的、标 `x-rebind-confirm` 的地址 (返回 `/a.b.c` 形式的根路径).
 * 这些地址改了以后, 后端要求确认: 已保存的站点 cookie / 代理凭据会随请求发往新地址.
 */
function rebindTargets(
  schema: JSONSchemaObject,
  patch: unknown,
  current: unknown,
  path: string,
): string[] {
  if (!isRecord(patch)) return [];
  const out: string[] = [];
  const properties = "properties" in schema ? (schema.properties ?? {}) : {};
  for (const [name, sub] of Object.entries(properties)) {
    if (typeof sub === "boolean" || !(name in patch)) continue;
    const here = `${path}.${name}`;
    const next = patch[name];
    const before = isRecord(current) ? current[name] : undefined;
    if (sub["x-rebind-confirm"] === true) {
      if (next !== before) out.push(`/${here}`);
    } else {
      out.push(...rebindTargets(sub, next, before, here));
    }
  }
  // 字典里的模型条目 (如 scraping.site_config.<站点>.proxy): 逐个条目往下找
  const entry = isDict(schema) ? schema.additionalProperties : undefined;
  if (entry && typeof entry !== "boolean") {
    for (const [key, value] of Object.entries(patch)) {
      const before = isRecord(current) ? current[key] : undefined;
      out.push(...rebindTargets(entry, value, before, `${path}.${key}`));
    }
  }
  return out;
}

const settingsSearchSchema = z.object({
  section: z.string().optional(),
});

export const Route = createFileRoute("/settings")({
  validateSearch: settingsSearchSchema,
  component: SettingsPage,
});

function SettingsPage() {
  const { t } = useTranslation("settings");
  const { section } = Route.useSearch();
  const navigate = Route.useNavigate();
  const narrow = useNarrowViewport("md");
  const { data: schema, isLoading: schemaLoading, error: schemaError } = useConfigSchema();
  const { data: values, isLoading: valuesLoading, error: valuesError } = useConfig();
  const saveMutation = useUpdateConfig();
  const queryClient = useQueryClient();
  const stageLabels = useStageLabels();
  const hintSeq = useRef(0);
  const [focus, setFocus] = useState<AffectedFocus | null>(null);
  const [rebind, setRebind] = useState<{
    key: string;
    patch: Record<string, unknown>;
    targets: string[];
  } | null>(null);

  const fetchSummary = (): Promise<ProvenanceSummaryResponse> =>
    queryClient.fetchQuery({ ...provenanceSummaryOptions(), staleTime: 0 });

  // 保存成功后的提示: 运行中 / 排队的任务与新设置的关系, 以及因这次保存而受影响的片.
  const notifyAfterSave = async (before: ProvenanceSummaryResponse | null) => {
    const [after, active] = await Promise.all([
      fetchSummary(),
      listTasks({ query: { status: ["queued", "running"], limit: 1 }, throwOnError: true }),
    ]);
    const running = active.data.total;
    const changed = after.stages.filter(
      (item) =>
        item.stale_settings > 0 &&
        before?.stages.find((old) => old.stage === item.stage)?.fingerprint !== item.fingerprint,
    );
    const anyAffected = after.stages.some((item) => item.stale_settings > 0);
    if (running === 0 && changed.length === 0) return;
    hintSeq.current += 1;
    const seq = hintSeq.current;
    const id = `settings-saved-hint-${seq}`;
    notifications.show({
      id,
      color: "blue",
      autoClose: 20000,
      message: (
        <Stack gap={4}>
          {running > 0 && <Text size="sm">{t("savedHint.tasks", { count: running })}</Text>}
          {changed.length > 0 && (
            <Text size="sm">
              {t("savedHint.affected", {
                count: changed.reduce((sum, item) => sum + item.stale_settings, 0),
                stages: changed
                  .map((item) => stageLabels[item.stage])
                  .join(t("savedHint.separator")),
              })}
            </Text>
          )}
          {anyAffected && (
            <Anchor
              component="button"
              type="button"
              size="sm"
              ta="left"
              onClick={() => {
                setFocus({ stage: changed[0]?.stage ?? null, nonce: seq });
                notifications.hide(id);
              }}
            >
              {t("savedHint.open")}
            </Anchor>
          )}
        </Stack>
      ),
    });
  };

  const submit = async (key: string, patch: Record<string, unknown>, confirmed: string[]) => {
    const before = await fetchSummary().catch(() => null);
    const body: Record<string, unknown> = { [key]: patch };
    if (confirmed.length > 0) body[CONFIRM_REBIND_KEY] = confirmed;
    saveMutation.mutate(
      { body },
      {
        onSuccess: () => {
          void notifyAfterSave(before).catch(() => undefined);
        },
      },
    );
  };

  // 保存被拒 (422) 时后端逐字段给的说明; 下一次提交或成功后 mutation 状态重置即消失.
  const serverErrors = useMemo(() => {
    const out: Record<string, string> = {};
    for (const item of extractFieldErrors(saveMutation.error)) {
      if (item.field_path && !(item.field_path in out)) out[item.field_path] = item.message;
    }
    return out;
  }, [saveMutation.error]);

  const resolvedSchema = useMemo(() => (schema ? resolveSchema(schema, schema) : null), [schema]);

  // 改了 solver 这类地址: 先弹窗确认, 确认后带 `_confirm_rebind` 提交.
  const save = (key: string, patch: Record<string, unknown>) => {
    const sectionSchema = resolvedSchema?.properties?.[key];
    const current = (values as Record<string, unknown> | undefined)?.[key];
    const targets =
      sectionSchema && typeof sectionSchema !== "boolean"
        ? rebindTargets(sectionSchema, patch, current, key)
        : [];
    if (targets.length > 0) {
      setRebind({ key, patch, targets });
      return;
    }
    void submit(key, patch, []);
  };

  const sectionKeys = useMemo(() => {
    if (!resolvedSchema?.properties) return [];
    return Object.entries(resolvedSchema.properties)
      .filter(([, value]) => typeof value !== "boolean" && !isHidden(value))
      .map(([key]) => key);
  }, [resolvedSchema]);

  const currentSection =
    (section && sectionKeys.includes(section) ? section : sectionKeys[0]) ?? null;

  const loading = schemaLoading || valuesLoading;
  const error = schemaError ?? valuesError;

  return (
    <Stack gap="md" pb={160}>
      <Title order={2}>{t("title")}</Title>
      <Text size="sm" c="dimmed">
        {t("saveNote")}
      </Text>

      <AffectedFilmsCard focus={focus} />

      <Modal
        opened={rebind !== null}
        onClose={() => setRebind(null)}
        title={t("rebindConfirm.title")}
        centered
      >
        <Stack gap="md">
          <Text size="sm">{t("rebindConfirm.body")}</Text>
          {rebind?.targets.map((target) => (
            <Code key={target}>{target.slice(1)}</Code>
          ))}
          <Group justify="flex-end">
            <Button variant="default" onClick={() => setRebind(null)}>
              {t("rebindConfirm.cancel")}
            </Button>
            <Button
              color="orange"
              disabled={saveMutation.isPending}
              loading={saveMutation.isPending}
              onClick={() => {
                if (rebind) void submit(rebind.key, rebind.patch, rebind.targets);
                setRebind(null);
              }}
            >
              {t("rebindConfirm.confirm")}
            </Button>
          </Group>
        </Stack>
      </Modal>

      {loading && (
        <Center py="xl">
          <Loader size="sm" />
        </Center>
      )}

      {error && (
        <Alert icon={<IconAlertCircle size={18} />} color="red" variant="light">
          {extractErrorMessage(error, t("config.loadError"))}
        </Alert>
      )}

      {!loading && !error && resolvedSchema && values && currentSection && (
        <Group align="flex-start" gap="lg" wrap={narrow ? "wrap" : "nowrap"}>
          {narrow ? (
            // 窄屏侧栏与表单无法并排: 220px 固定导航会把字段压到几十像素宽.
            <Select
              w="100%"
              allowDeselect={false}
              value={currentSection}
              onChange={(key) => {
                if (key) void navigate({ search: { section: key } });
              }}
              data={sectionKeys.map((key) => ({
                value: key,
                // Schema 顶层分组名运行时才知, 动态表单例外.
                label: t(`tabs.${key}` as never, { defaultValue: key }),
              }))}
            />
          ) : (
            <Paper withBorder p="xs" w={220} style={{ position: "sticky", top: 12, flexShrink: 0 }}>
              <Stack gap={4}>
                {sectionKeys.map((key) => (
                  <NavLink
                    key={key}
                    // Schema 顶层分组名运行时才知, 动态表单例外.
                    label={t(`tabs.${key}` as never, { defaultValue: key })}
                    active={currentSection === key}
                    onClick={() => void navigate({ search: { section: key } })}
                    variant="filled"
                    style={{ borderRadius: "var(--mantine-radius-md)" }}
                  />
                ))}
              </Stack>
            </Paper>
          )}

          <Box style={{ flex: 1, minWidth: 0 }}>
            {sectionKeys.map((key) => {
              if (key !== currentSection) return null;
              const sectionSchema = resolvedSchema.properties?.[key];
              if (!sectionSchema || typeof sectionSchema === "boolean") return null;
              // Schema 顶层 key 运行时才知; 桥接到按 section 切分的表单 values.
              const sectionValues = (values as Record<string, Record<string, unknown>>)[key] ?? {};
              return (
                <Paper key={key} withBorder p="md">
                  <Text fw={600} mb="md">
                    {/* Schema 顶层分组名运行时才知, 动态表单例外. */}
                    {t(`tabs.${key}` as never, { defaultValue: key })}
                  </Text>
                  {t(`sections.${key}` as never, { defaultValue: "" }) ? (
                    <Text size="sm" c="dimmed" mb="md">
                      {t(`sections.${key}` as never)}
                    </Text>
                  ) : null}
                  {key === "test_mode" ? <TestModeCard /> : null}
                  {key === "llm" ? <LlmServiceCard /> : null}
                  {key === "discard" ? <DiscardMovieNfoCard /> : null}
                  <SchemaForm
                    schema={sectionSchema}
                    prefix={key}
                    values={sectionValues}
                    i18nPrefix="settings:fields"
                    actionsPlacement="affix"
                    onSave={(patch) => save(key, patch)}
                    saving={saveMutation.isPending}
                    serverErrors={serverErrors}
                  />
                </Paper>
              );
            })}
          </Box>
        </Group>
      )}
    </Stack>
  );
}
