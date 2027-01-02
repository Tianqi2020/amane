import {
  Alert,
  Box,
  Button,
  Collapse,
  Group,
  SimpleGrid,
  Stack,
  UnstyledButton,
} from "@mantine/core";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { useForm } from "@tanstack/react-form";
import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { useTranslation } from "react-i18next";
import { UnsavedChangesBar } from "@/components/common/unsaved-changes-bar";
import { isRecord } from "@/lib/utils";
import { encodeFormBody, markRemovedEntries } from "./encode";
import { deepEqual, minimalPatch, rebase, valueAt } from "./rebase"; // (fork)
import { FieldRouter } from "./fields";
import { ServerErrorsContext } from "./fields/server-errors";
import type { SaveError } from "./save-error"; // (fork)
import { useFieldPathLabel } from "./hooks/use-field-path-label"; // (fork)
import { focusWithin, useSettingsFocus } from "@/components/settings-layout/settings-focus"; // (fork)
import type { JSONSchemaObject } from "./schema";
import {
  createSchemaValidator,
  isArray,
  isBool,
  isDict,
  isEnum,
  isHidden,
  isLibrary,
  isNumeric,
  isObject,
  isPath,
  isText,
} from "./schema";

/** Keys that stay full-width even when `fieldLayout="grid"`. */
const WIDE_TEXT_KEYS = new Set([
  "title",
  "plot",
  "overview",
  "description",
  "body",
  "notes",
  "comment",
  "summary",
]);

function isCompactFormField(key: string, schema: JSONSchemaObject): boolean {
  if (isHidden(schema)) return false;
  if (
    isArray(schema) ||
    isDict(schema) ||
    isObject(schema) ||
    isPath(schema) ||
    isLibrary(schema)
  ) {
    return false;
  }
  if (isText(schema) && schema["x-long"] === true) {
    return false;
  }
  if (WIDE_TEXT_KEYS.has(key)) return false;
  return isText(schema) || isNumeric(schema) || isEnum(schema) || isBool(schema);
}

interface FieldNode {
  key: string;
  schema: JSONSchemaObject;
}

/** Consecutive compact scalars become 2-col rows; everything else is a full-width row. */
function layoutFieldRows(
  properties: NonNullable<JSONSchemaObject["properties"]>,
  grid: boolean,
): FieldNode[][] {
  const nodes: FieldNode[] = [];
  for (const [key, schema] of Object.entries(properties)) {
    if (typeof schema === "boolean") continue;
    if (isHidden(schema)) continue;
    nodes.push({ key, schema });
  }
  if (!grid) return nodes.map((n) => [n]);

  const rows: FieldNode[][] = [];
  let run: FieldNode[] = [];
  const flush = () => {
    if (run.length === 0) return;
    if (run.length === 1) {
      rows.push(run);
    } else {
      for (let i = 0; i < run.length; i += 2) {
        rows.push(run.slice(i, i + 2));
      }
    }
    run = [];
  };
  for (const node of nodes) {
    if (isCompactFormField(node.key, node.schema)) {
      run.push(node);
    } else {
      flush();
      rows.push([node]);
    }
  }
  flush();
  return rows;
}

interface SchemaFormProps {
  /**
   * The schema describing this form's fields. All $ref should be resolved.
   * Each entry in `schema.properties` is rendered as a field via FieldRouter.
   */
  schema: JSONSchemaObject;
  /**
   * Path prefix prepended to field names (e.g., "scraping").
   * Field names become `${prefix}.${fieldKey}`, matching the nested defaultValues structure.
   */
  prefix: string;
  /** Initial values scoped to this form's fields (flat key→value for each property in schema). */
  values: Record<string, unknown>;
  /** i18n lookup prefix: "namespace:pathPrefix" (e.g., "settings:fields"). */
  i18nPrefix: string;
  /** (fork) `patch` 模式带 `onSaved`: 这次提交存成功后调用它, 表单才算自己存成了; 失败、取消不调. */
  onSave: (patch: Record<string, unknown>, onSaved?: () => void) => void;
  saving: boolean;
  /**
   * Where dirty save/reset actions appear.
   * - `affix`: fixed viewport-bottom bar (settings page and metadata/actor edit modals).
   * - `inline`: sticky to the nearest scrollport (embedded / create forms).
   * @default "inline"
   */
  actionsPlacement?: "affix" | "inline";
  /**
   * - `patch` (default): dirty-gated save bar; `onSave` receives only changed fields.
   * - `create`: always-visible submit bar; `onSave` receives the full form values.
   */
  mode?: "patch" | "create";
  /** Override the primary action label (defaults: save / submit by mode). */
  submitLabel?: string;
  /** Extra disable gate for the primary action (e.g. parent envelope fields incomplete). */
  submitDisabled?: boolean;
  /** (fork) 新建表单里「这几项至少填一项」; schema 的 `required` 新建时一律拦. */
  requireOneOf?: { keys: readonly string[]; message: string };
  /**
   * Field arrangement.
   * - `stack` (default): one field per row.
   * - `grid`: consecutive short scalars share a 2-col row on `sm+`.
   */
  fieldLayout?: "stack" | "grid";
  /**
   * 服务端校验失败时逐字段的说明 (`field_path` → 消息, 路径与表单字段名一致, 如 `llm.local_service.command`).
   * 显示在对应字段下; 只用来显示 (不参与校验, 不锁保存按钮); 表单里任何值一变就整体清掉. 表单里找不到的字段忽略 (调用方另行提示).
   */
  serverErrors?: Record<string, string>;
  /** (fork) 上一次保存失败的那一段与原因; 是本表单那一段时显示在保存栏里. */
  saveError?: SaveError;
  /**
   * (fork) 保存接口对补丁做深度合并 (`PATCH /config`): 只提交改了的条目与子字段. 别的接口整字段替换, 不给.
   */
  deepPatch?: boolean;
  /**
   * (fork) 放进底部「高级」折叠区 (默认收起) 的字段名; 不给或为空时不显示折叠区.
   * 只影响显示位置, 表单值与提交不变.
   */
  advancedKeys?: readonly string[];
  /** (fork) 折叠区标题, 给了 advancedKeys 时必填. */
  advancedLabel?: string;
  /** (fork) 外部指定表单 id (弹窗页脚的保存按钮用 `form` 属性提交它); 不给则自动生成. */
  formId?: string;
  /** (fork) `create` 模式不渲染自带的提交栏 (由外部页脚负责提交). */
  hideCreateActions?: boolean;
  /** (fork) 有没有未保存的改动, 变化时告诉外面 (分段页在分段标签上标点). */
  onDirtyChange?: (dirty: boolean) => void;
  /** (fork) 各项的设置路径前缀 (`data-setting-path`); 缺省同 `prefix`. */
  settingPath?: string;
}

/** (fork) 把「有没有未保存的改动」报给外面. */
function DirtyReporter({
  dirty,
  onChange,
}: {
  dirty: boolean;
  onChange: (dirty: boolean) => void;
}) {
  useEffect(() => onChange(dirty), [dirty, onChange]);
  return null;
}

const NO_ERRORS: Record<string, string> = {};

/** (fork) 一次提交: 交出去的内容与提交时的服务端值. */
type Submission = { submitted: Record<string, unknown>; baseline: Record<string, unknown> };

export function SchemaForm({
  schema,
  prefix,
  i18nPrefix,
  values,
  onSave,
  saving,
  actionsPlacement = "inline",
  mode = "patch",
  submitLabel,
  submitDisabled = false,
  requireOneOf,
  fieldLayout = "stack",
  serverErrors,
  saveError,
  deepPatch = false,
  advancedKeys,
  formId: formIdProp,
  hideCreateActions = false,
  advancedLabel,
  onDirtyChange,
  settingPath = prefix,
}: SchemaFormProps) {
  const { t } = useTranslation("common");
  const autoFormId = useId();
  const formId = formIdProp ?? autoFormId;
  const properties = useMemo(() => schema.properties ?? {}, [schema.properties]);
  const isCreate = mode === "create";
  const [basicProps, advancedProps] = useMemo(() => {
    if (!advancedKeys || advancedKeys.length === 0) return [properties, null];
    const adv = new Set(advancedKeys);
    const basic: typeof properties = {};
    const more: typeof properties = {};
    for (const [key, value] of Object.entries(properties))
      (adv.has(key) ? more : basic)[key] = value;
    return [basic, Object.keys(more).length > 0 ? more : null];
  }, [properties, advancedKeys]);
  const rows = useMemo(
    () => layoutFieldRows(basicProps, fieldLayout === "grid"),
    [basicProps, fieldLayout],
  );
  const advancedRows = useMemo(
    () => (advancedProps ? layoutFieldRows(advancedProps, fieldLayout === "grid") : []),
    [advancedProps, fieldLayout],
  );
  // (fork) 要跳到的那一项在「高级」里时先展开.
  const focus = useSettingsFocus();
  const focusAdvanced =
    advancedProps !== null &&
    Object.keys(advancedProps).some((key) => focusWithin(focus, `${settingPath}.${key}`) !== null);
  const [advancedOpen, setAdvancedOpen] = useState(focusAdvanced);
  const [seenFocus, setSeenFocus] = useState(focus);
  if (seenFocus !== focus) {
    setSeenFocus(focus);
    if (focusAdvanced) setAdvancedOpen(true);
  }

  // Build defaultValues as { [prefix]: { field1: val1, field2: val2, ... } }
  // TanStack Form resolves dot-path names like "prefix.field1" to this nested object.
  const defaultValues = useMemo(() => {
    const fields: Record<string, unknown> = {};
    for (const fieldKey of Object.keys(properties)) {
      const fieldSchema = properties[fieldKey];
      if (Object.prototype.hasOwnProperty.call(values, fieldKey)) {
        fields[fieldKey] = values[fieldKey];
      } else if (typeof fieldSchema !== "boolean" && "default" in fieldSchema) {
        fields[fieldKey] = fieldSchema.default;
      } else {
        fields[fieldKey] = null;
      }
    }
    return { [prefix]: fields };
  }, [prefix, properties, values]);

  const defaultsRef = useRef(defaultValues);
  useLayoutEffect(() => {
    defaultsRef.current = defaultValues;
  }, [defaultValues]);

  // patch 模式的 diff 基准必须与表单初值同源: 缺失字段在表单里按 schema 默认值展开,
  // 若基准取原始 `values`, 空值字段会被判成改动, 未编辑也弹出保存条.
  const baseline = useMemo(
    () => encodeFormBody(schema, { ...defaultValues[prefix] }),
    [schema, defaultValues, prefix],
  );

  // JSON Schema 约束校验器 - 投影逐字段错误到 TanStack Form 的 field.meta.errors.
  // i18next 的 t 只接受字面量 key, 校验消息 key 是动态拼接的, 故经 as never 适配
  // (与 use-schema-i18n.ts 的既有约定一致).
  const validate = useMemo(
    () =>
      createSchemaValidator(
        prefix,
        properties,
        (key, opts) => String(t(key as never, opts as never)),
        isCreate ? { required: schema.required, oneOf: requireOneOf } : undefined,
      ),
    [prefix, properties, t, isCreate, schema.required, requireOneOf],
  );

  // (fork) 表单现在的内容取自哪一份服务端值 (`adopted`). 提交与「有没有改动」都对照它, 不对照最新的服务端值:
  // 之后到达的服务端值经三方合并进表单 (见下方), 判断「哪些条目是用户删的」同样只能对照这一份.
  const [adopted, setAdoptedState] = useState(baseline);
  const adoptedRef = useRef(baseline);
  const setAdopted = useCallback((next: Record<string, unknown>) => {
    adoptedRef.current = next;
    setAdoptedState(next);
  }, []);
  // (fork) 提交了、还没确认成功的内容, 以及提交时的服务端值.
  const pendingRef = useRef<Submission | null>(null);
  // (fork) 保存成功的那一次提交. 只认自己交的: 同一 section 别的块存成功、本次被拒或取消, 都不算.
  const [confirmed, setConfirmed] = useState<Submission | null>(null);
  const seenBaselineRef = useRef(baseline);
  // (fork) 两边都改了的项: 按页面上的值提交, 但要告诉用户别处刚改过.
  const [conflicts, setConflicts] = useState<string[][]>([]);

  const form = useForm({
    defaultValues,
    validators: { onChange: validate },
    onSubmit: ({ value }) => {
      const sectionVal = isRecord(value) && isRecord(value[prefix]) ? value[prefix] : {};
      // create: 提交完整表单值; patch: 只提交相对初始值有变化的字段
      if (isCreate) {
        onSave(encodeFormBody(schema, { ...sectionVal }));
        return;
      }
      const encoded = encodeFormBody(schema, { ...sectionVal });
      const patch: Record<string, unknown> = {};
      for (const [field, val] of Object.entries(encoded)) {
        const before = adoptedRef.current[field];
        if (deepEqual(val, before)) continue;
        patch[field] = deepPatch
          ? minimalPatch(properties[field], before, val)
          : markRemovedEntries(properties[field], before, val); // (fork)
      }
      if (Object.keys(patch).length > 0) {
        const submission = { submitted: encoded, baseline: seenBaselineRef.current };
        pendingRef.current = submission;
        onSave(patch, () => {
          setConfirmed(submission);
          // (fork) 藏起来的分段里副作用停着, 「未保存」的标记要在这里直接撤; 提交后又改过的不撤.
          const latest: unknown = form.state.values;
          const now = isRecord(latest) && isRecord(latest[prefix]) ? latest[prefix] : {};
          if (deepEqual(encodeFormBody(schema, { ...now }), encoded)) onDirtyChange?.(false);
        });
      }
    },
  });

  const currentValues = useCallback((): Record<string, unknown> => {
    const current =
      isRecord(form.state.values) && isRecord(form.state.values[prefix])
        ? form.state.values[prefix]
        : {};
    return { ...current };
  }, [form, prefix]);
  // (fork) 把服务端新值合进表单: 没动过的项跟新值走, 改过的保留页面上的值.
  const adopt = useCallback(
    (from: Record<string, unknown>) => {
      const incoming = defaultsRef.current[prefix] as Record<string, unknown>;
      const current = currentValues();
      const merged = rebase(schema, from, incoming, current);
      const next = merged.value as Record<string, unknown>;
      if (!deepEqual(next, current)) form.setFieldValue(prefix as never, next as never);
      setAdopted(seenBaselineRef.current);
      const pending = pendingRef.current;
      // 正在保存的项回来的是服务端写法 (如密钥占位), 不算别处改的.
      const fresh = merged.conflicts.filter(
        (path) =>
          pending === null || !deepEqual(valueAt(current, path), valueAt(pending.submitted, path)),
      );
      setConflicts((old) =>
        [...new Map([...old, ...fresh].map((path) => [path.join("\n"), path])).values()].filter(
          (path) => !deepEqual(valueAt(current, path), valueAt(incoming, path)),
        ),
      );
    },
    [schema, prefix, form, currentValues, setAdopted],
  );
  // (fork) 保存成功: 提交的内容就是服务端现在的内容. 服务端给回的写法可能不同 (凭据回来是遮蔽占位、规范化),
  // 新值到达时按「没动过」跟上; 和保存前完全一样时表单初值根本不变, 也不能一直显示「有未保存的更改」.
  useEffect(() => {
    const pending = pendingRef.current;
    if (pending === null || pending !== confirmed) return;
    pendingRef.current = null;
    setConflicts([]);
    if (deepEqual(seenBaselineRef.current, pending.baseline)) setAdopted(pending.submitted);
    else adopt(pending.submitted); // 新值先到了
  }, [confirmed, adopt, setAdopted]);
  useEffect(() => {
    if (deepEqual(baseline, seenBaselineRef.current)) return;
    seenBaselineRef.current = baseline;
    adopt(adoptedRef.current);
  }, [baseline, adopt]);

  // 服务端逐字段错误: 只用来显示 (经 context 交给字段), 不写进表单校验, 不会锁住保存按钮;
  // 表单里任何一个值变了就整体清掉 (错误是针对上一次提交的内容).
  const [dismissed, setDismissed] = useState<Record<string, string> | undefined>();
  const shownErrors = serverErrors && serverErrors !== dismissed ? serverErrors : NO_ERRORS;
  // (fork) 保存栏里的失败原因同样处理
  const [dismissedSave, setDismissedSave] = useState<SaveError>();
  const ownError = saveError?.section === prefix ? saveError : undefined;
  const barError = ownError !== dismissedSave ? ownError?.message : undefined;
  useEffect(() => {
    if (!ownError && (!serverErrors || Object.keys(serverErrors).length === 0)) return;
    const base = JSON.stringify(form.state.values);
    const sub = form.store.subscribe(() => {
      if (JSON.stringify(form.state.values) === base) return;
      setDismissed(serverErrors);
      setDismissedSave(ownError);
    });
    return () => sub.unsubscribe();
  }, [form, serverErrors, ownError]);

  const handleReset = useCallback(() => {
    form.reset(defaultValues);
    seenBaselineRef.current = baseline;
    setAdopted(baseline); // (fork)
    pendingRef.current = null; // (fork)
    setConflicts([]);
  }, [form, defaultValues, baseline, setAdopted]);

  // (fork) 提示里的项名: 各级用字段的显示名, 字典的键原样.
  const pathLabel = useFieldPathLabel(schema, prefix, i18nPrefix);

  const primaryLabel =
    submitLabel ??
    (isCreate ? t("actions.submit") : saving ? t("actions.saving") : t("actions.save"));

  const actions = (
    <form.Subscribe
      selector={(s) => {
        const current = isRecord(s.values) && isRecord(s.values[prefix]) ? s.values[prefix] : {};
        return {
          dirty: !deepEqual(encodeFormBody(schema, { ...current }), adopted),
          isValid: s.isValid,
        };
      }}
    >
      {({ dirty, isValid }) => {
        if (isCreate) {
          if (hideCreateActions) return null;
          return (
            <Box mt="md">
              <Group justify="flex-end">
                <Button
                  type="submit"
                  form={formId}
                  disabled={saving || !isValid || submitDisabled}
                  loading={saving}
                >
                  {primaryLabel}
                </Button>
              </Group>
            </Box>
          );
        }

        return (
          <>
            {onDirtyChange && <DirtyReporter dirty={dirty} onChange={onDirtyChange} />}
            <UnsavedChangesBar
              dirty={dirty}
              saving={saving}
              saveDisabled={!isValid || submitDisabled}
              formId={formId}
              onDiscard={handleReset}
              submitLabel={submitLabel}
              error={barError}
              placement={actionsPlacement === "affix" ? "affix" : "sticky"}
            />
          </>
        );
      }}
    </form.Subscribe>
  );

  const renderRows = (list: FieldNode[][]): ReactNode[] =>
    list.map((row, rowIdx) => {
      const fields = row.map(({ key, schema: fieldSchema }) => (
        // (fork) 标出设置路径, 供搜索结果跳过来
        <Box key={key} data-setting-path={`${settingPath}.${key}`}>
          <FieldRouter
            name={`${prefix}.${key}`}
            schema={fieldSchema}
            form={form}
            i18nPrefix={i18nPrefix}
          />
        </Box>
      ));
      const rowStyle =
        rowIdx > 0 ? { borderTop: "1px solid var(--mantine-color-default-border)" } : undefined;
      if (row.length === 1) {
        return (
          <Box key={row[0].key} style={rowStyle}>
            {fields[0]}
          </Box>
        );
      }
      return (
        <SimpleGrid
          key={`row-${rowIdx}-${row[0].key}`}
          cols={{ base: 1, sm: 2 }}
          spacing="md"
          style={rowStyle}
        >
          {fields}
        </SimpleGrid>
      );
    });
  const fieldBlocks = renderRows(rows);
  const advancedHasServerError =
    advancedProps !== null &&
    Object.keys(shownErrors).some((path) =>
      Object.keys(advancedProps).some(
        (key) => path === `${prefix}.${key}` || path.startsWith(`${prefix}.${key}.`),
      ),
    );

  return (
    <Stack
      component="form"
      id={formId}
      gap="md"
      onSubmit={(e) => {
        e.preventDefault();
        form.handleSubmit();
      }}
    >
      <ServerErrorsContext.Provider value={shownErrors}>
        <Stack gap={0}>{fieldBlocks}</Stack>
        {advancedRows.length > 0 && (
          <Box style={{ borderTop: "1px solid var(--mantine-color-default-border)" }} pt="sm">
            <UnstyledButton type="button" onClick={() => setAdvancedOpen((open) => !open)}>
              <Group gap={4} c="dimmed">
                {advancedOpen ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
                <span style={{ fontSize: "var(--mantine-font-size-sm)" }}>
                  {advancedLabel} ({advancedRows.flat().length})
                </span>
              </Group>
            </UnstyledButton>
            {/* 折叠区里有字段报错 (服务端或校验没过) 时强制展开, 免得保存按钮灰了却看不到原因. */}
            <form.Subscribe selector={(st) => st.isValid}>
              {(isValid) => (
                <Collapse expanded={advancedOpen || !isValid || advancedHasServerError}>
                  <Stack gap={0}>{renderRows(advancedRows)}</Stack>
                </Collapse>
              )}
            </form.Subscribe>
          </Box>
        )}
      </ServerErrorsContext.Provider>
      {!isCreate && conflicts.length > 0 && (
        <Alert color="yellow" role="status">
          {t("settingsForm.changedElsewhere", {
            names: conflicts.map((path) => pathLabel(path)).join(t("settingsForm.nameSeparator")),
          })}
        </Alert>
      )}
      {actions}
    </Stack>
  );
}
