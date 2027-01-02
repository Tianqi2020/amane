import { Alert, Anchor, Box, Center, Code, Group, Loader, Stack, Text, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconAlertCircle } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Navigate, useLocation } from "@tanstack/react-router";
import { useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import {
  getRestartPendingOptions,
  provenanceSummaryOptions,
} from "@/client/@tanstack/react-query.gen";
import { listTasks } from "@/client/sdk.gen";
import type { ProvenanceSummaryResponse } from "@/client/types.gen";
import {
  AffectedFilmsCard,
  type AffectedFocus,
  useStageLabels,
} from "@/components/provenance/affected-films-card";
import { FormModal } from "@/components/common/form-modal";
import { isDict, type JSONSchemaObject, resolveSchema } from "@/components/schema-form/schema";
import { findSettingsTarget, resolveSettingsLayout } from "@/components/settings-layout/resolve";
import { SettingsNav, SettingsPageBody } from "@/components/settings-layout/settings-layout-view";
import { SettingsSearchBox } from "@/components/settings-layout/settings-search-box"; // (fork)
import { SettingsSearchResults } from "@/components/settings-layout/settings-search-results"; // (fork)
import {
  RestartPendingBanner,
  useRestartFieldLabel,
} from "@/components/settings-layout/restart-pending-banner";
import { useConfig, useConfigSchema, useUpdateConfig } from "@/hooks/use-config";
import { useNarrowViewport } from "@/hooks/use-narrow-viewport";
import { useRestartServer } from "@/hooks/use-restart-server";
import { extractClearConfirm, extractErrorMessage, extractFieldErrors } from "@/lib/api-error";
import { notificationColor } from "@/lib/ui-colors";

/** 请求体保留键: 用户已确认这些地址改了之后, 已保存的凭据照旧发往新地址 (后端 `config/secrets.py::CONFIRM_KEY`). */
const CONFIRM_REBIND_KEY = "_confirm_rebind";
/** (fork) 请求体保留键: 用户已确认清空这些已保存的凭据 / 站点出口 (后端 `config/clear_guard.py::CLEAR_CONFIRM_KEY`). */
const CONFIRM_CLEAR_KEY = "_confirm_clear";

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
  // (fork) 页内要滚到的块 (块锚点, 见 settings-layout/resolve.ts); 旧页 id 的链接会自动带上.
  block: z.string().optional(),
  // (fork) 要跳到的那一项设置 (设置路径), 如搜索结果 `scraping.site_config.javdb.cookie`.
  field: z.string().optional(),
  // (fork) 设置搜索的词; 有词时右侧换成搜索结果.
  q: z.string().optional().catch(undefined),
  // (fork) 「依赖项」页的页签与日志里选中的程序
  tab: z.enum(["status", "settings", "log"]).optional().catch(undefined),
  item: z.string().optional(),
});

export const Route = createFileRoute("/settings")({
  validateSearch: settingsSearchSchema,
  component: SettingsPage,
});

function SettingsPage() {
  const { t } = useTranslation("settings");
  const { section, block, field, q } = Route.useSearch();
  const jump = useLocation({ select: (l) => l.state.key ?? "" });
  const navigate = Route.useNavigate();
  const narrow = useNarrowViewport("md");
  const { data: schema, isLoading: schemaLoading, error: schemaError } = useConfigSchema();
  const { data: values, isLoading: valuesLoading, error: valuesError } = useConfig();
  const saveMutation = useUpdateConfig({ handlesClearConfirm: true });
  const queryClient = useQueryClient();
  const stageLabels = useStageLabels();
  const hintSeq = useRef(0);
  const [focus, setFocus] = useState<AffectedFocus | null>(null);
  const [rebind, setRebind] = useState<{
    key: string;
    patch: Record<string, unknown>;
    targets: string[];
    onSaved?: () => void;
  } | null>(null);
  // (fork) 后端回 409: 这次保存会清空已保存的凭据 / 出口, 等用户确认.
  const [clearing, setClearing] = useState<{
    key: string;
    patch: Record<string, unknown>;
    rebind: string[];
    paths: string[];
    onSaved?: () => void;
  } | null>(null);

  const restartServer = useRestartServer();
  const restartLabel = useRestartFieldLabel();

  // (fork) 保存后: 这次保存新增了要重启才生效的设置, 就问一次是否现在重启 (不能从界面重启就提示手动重启).
  const fetchRestartPending = () =>
    queryClient.fetchQuery({ ...getRestartPendingOptions(), staleTime: 0 });
  const restartUnknown = () =>
    notifications.show({
      color: notificationColor("warning"),
      message: t("restartPending.unknown"),
    });
  const promptRestart = async (before: string[] | null) => {
    // 保存前那次没读到: 分不出哪些是这次新增的, 不弹重启询问, 只说明.
    if (before === null) {
      restartUnknown();
      return;
    }
    const after = await fetchRestartPending();
    const added = after.fields.filter((path) => !before.includes(path));
    if (added.length === 0) return;
    const names = added.map(restartLabel).join(t("restartPending.separator"));
    if (after.can_restart) {
      restartServer.mutate(t("restartPending.prompt", { names }));
    } else {
      notifications.show({
        color: notificationColor("warning"),
        message: t("restartPending.later", { names }),
      });
    }
  };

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
      color: "teal",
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

  const submit = async (
    key: string,
    patch: Record<string, unknown>,
    confirmed: string[],
    clears: string[] = [],
    onSaved?: () => void,
  ) => {
    const [before, restartBefore] = await Promise.all([
      fetchSummary().catch(() => null),
      fetchRestartPending()
        .then((data) => data.fields)
        .catch(() => null),
    ]);
    const body: Record<string, unknown> = { [key]: patch };
    if (confirmed.length > 0) body[CONFIRM_REBIND_KEY] = confirmed;
    if (clears.length > 0) body[CONFIRM_CLEAR_KEY] = clears;
    saveMutation.mutate(
      { body },
      {
        onSuccess: () => {
          onSaved?.(); // (fork)
          void notifyAfterSave(before).catch(() =>
            notifications.show({
              color: notificationColor("warning"),
              message: t("savedHint.failed"),
            }),
          );
          void promptRestart(restartBefore).catch(restartUnknown);
        },
        onError: (error) => {
          const paths = extractClearConfirm(error);
          if (paths.length > 0) setClearing({ key, patch, rebind: confirmed, paths, onSaved });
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
  // (fork) 保存栏里显示失败原因 (含说不出是哪一项的整句说明); 409 要确认清空的走弹窗, 不算
  const { error: failure, variables: sent } = saveMutation;
  const saveError = useMemo(() => {
    const section = Object.keys(sent?.body ?? {}).find((name) => !name.startsWith("_"));
    if (!failure || !section || extractClearConfirm(failure).length > 0) return undefined;
    return {
      section,
      message: extractErrorMessage(failure, t("toast.operationFailed", { ns: "common" })),
    };
  }, [failure, sent, t]);

  const resolvedSchema = useMemo(() => (schema ? resolveSchema(schema, schema) : null), [schema]);

  // 改了 solver 这类地址: 先弹窗确认, 确认后带 `_confirm_rebind` 提交.
  const save = (key: string, patch: Record<string, unknown>, onSaved?: () => void) => {
    const sectionSchema = resolvedSchema?.properties?.[key];
    const current = (values as Record<string, unknown> | undefined)?.[key];
    const targets =
      sectionSchema && typeof sectionSchema !== "boolean"
        ? rebindTargets(sectionSchema, patch, current, key)
        : [];
    if (targets.length > 0) {
      setRebind({ key, patch, targets, onSaved });
      return;
    }
    void submit(key, patch, [], [], onSaved);
  };

  // 分组与页由 settings-layout 登记表决定 (fork); `?section=` 可以是页 id, 也可以是旧的 section 名.
  const layout = useMemo(
    () => (resolvedSchema ? resolveSettingsLayout(resolvedSchema) : []),
    [resolvedSchema],
  );
  const landing = findSettingsTarget(layout, section, block);
  const currentPage = landing?.page ?? null;
  const navGroups = useMemo(
    () => layout.map((group) => ({ ...group, pages: group.pages.filter((page) => !page.hidden) })),
    [layout],
  );

  const loading = schemaLoading || valuesLoading;
  const error = schemaError ?? valuesError;

  // (fork) 旧链接 (`?section=` 是已并走的旧页 id 或 section 名) 落到新位置后, 把地址改成新页 id.
  if (!loading && !error && section && currentPage && section !== currentPage.id) {
    return (
      <Navigate
        to="/settings"
        search={{
          section: currentPage.id,
          ...(landing?.anchor ? { block: landing.anchor } : {}),
          ...(field ? { field } : {}),
        }}
        replace
      />
    );
  }

  return (
    <Stack gap="md" pb={160}>
      <Title order={2}>{t("title")}</Title>
      <Text size="sm" c="dimmed">
        {t("saveNote")}
      </Text>

      <RestartPendingBanner />

      <AffectedFilmsCard focus={focus} />

      <FormModal
        opened={rebind !== null}
        onClose={() => setRebind(null)}
        title={t("rebindConfirm.title")}
        size="simple"
        stickyFooter={false}
        submitting={saveMutation.isPending}
        submitColor="yellow"
        submitLabel={t("rebindConfirm.confirm")}
        cancelLabel={t("rebindConfirm.cancel")}
        onSubmit={() => {
          if (rebind) void submit(rebind.key, rebind.patch, rebind.targets, [], rebind.onSaved);
          setRebind(null);
        }}
      >
        <Stack gap="md">
          <Text size="sm">{t("rebindConfirm.body")}</Text>
          {rebind?.targets.map((target) => (
            <Code key={target}>{target.slice(1)}</Code>
          ))}
        </Stack>
      </FormModal>

      <FormModal
        opened={clearing !== null}
        onClose={() => setClearing(null)}
        title={t("clearConfirm.title")}
        size="simple"
        stickyFooter={false}
        submitting={saveMutation.isPending}
        submitColor="red"
        submitLabel={t("clearConfirm.confirm")}
        cancelLabel={t("clearConfirm.cancel")}
        onSubmit={() => {
          if (clearing) {
            const { key, patch, rebind, paths, onSaved } = clearing;
            void submit(key, patch, rebind, paths, onSaved);
          }
          setClearing(null);
        }}
      >
        <Stack gap="md">
          <Text size="sm">{t("clearConfirm.body")}</Text>
          {clearing?.paths.map((path) => (
            <Code key={path}>{path}</Code>
          ))}
        </Stack>
      </FormModal>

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

      {!loading && !error && resolvedSchema && values && currentPage && (
        <Group align="flex-start" gap="lg" wrap={narrow ? "wrap" : "nowrap"}>
          <SettingsNav
            groups={navGroups}
            current={currentPage.id}
            narrow={narrow}
            onSelect={(id) => void navigate({ search: { section: id } })}
            search={
              <SettingsSearchBox
                value={q ?? ""}
                onChange={(next) =>
                  void navigate({
                    search: (before) => ({ ...before, q: next || undefined }),
                    replace: true,
                  })
                }
              />
            }
          />
          <Box style={{ flex: 1, minWidth: 0 }}>
            {q ? <SettingsSearchResults query={q} /> : null}
            {/* (fork) 搜索时表单只是藏起来, 不卸载: 没保存的内容还在. */}
            <Box style={q ? { display: "none" } : undefined}>
              <SettingsPageBody
                key={currentPage.id}
                page={currentPage}
                root={resolvedSchema}
                scrollTo={landing?.anchor ?? null}
                focus={q ? null : (field ?? null)}
                nonce={jump}
                // Schema 顶层 key 运行时才知; 桥接到按 section 切分的表单 values.
                values={values as Record<string, Record<string, unknown>>}
                onSave={save}
                saving={saveMutation.isPending}
                serverErrors={serverErrors}
                saveError={saveError}
              />
            </Box>
          </Box>
        </Group>
      )}
    </Stack>
  );
}
