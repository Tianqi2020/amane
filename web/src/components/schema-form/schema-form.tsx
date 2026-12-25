import { Box, Button, Collapse, Group, SimpleGrid, Stack, UnstyledButton } from "@mantine/core";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { useForm } from "@tanstack/react-form";
import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { UnsavedChangesBar } from "@/components/common/unsaved-changes-bar";
import { isRecord } from "@/lib/utils";
import { encodeFormBody, markRemovedEntries } from "./encode";
import { FieldRouter } from "./fields";
import { ServerErrorsContext } from "./fields/server-errors";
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

/** Deep equality check for config values (handles primitives, arrays, objects). */
function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (a == null || b == null) return a === b;
  if (typeof a !== typeof b) return false;
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    return a.every((v, i) => deepEqual(v, b[i]));
  }
  if (isRecord(a) && isRecord(b)) {
    const keysA = Object.keys(a);
    const keysB = Object.keys(b);
    if (keysA.length !== keysB.length) return false;
    return keysA.every((k) => deepEqual(a[k], b[k]));
  }
  return false;
}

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
  onSave: (patch: Record<string, unknown>) => void;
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
  /**
   * (fork) 本表单这个 section 最近一次保存成功的时间 (mutation 的 submittedAt).
   * 变化后, 服务端新值到达时若表单自提交后没再改过, 就以新值重置表单 (凭据回来是遮蔽占位, 不重置会一直显示未保存).
   */
  savedAt?: number;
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
  fieldLayout = "stack",
  serverErrors,
  savedAt,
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
      createSchemaValidator(prefix, properties, (key, opts) =>
        String(t(key as never, opts as never)),
      ),
    [prefix, properties, t],
  );

  // (fork) 最近一次提交时的表单内容与当前的比较基准, 见下方「保存成功后的基准」.
  const submittedRef = useRef<Record<string, unknown> | null>(null);

  const [savedBaseline, setSavedBaseline] = useState<Record<string, unknown> | null>(null);
  const effectiveBaseline = savedBaseline ?? baseline;
  // (fork) 表单现在的内容取自哪一份服务端值. 改过没保存时, 之后到达的服务端值不进表单; 判断「哪些条目是用户删的」只能对照这一份,
  // 否则别处刚加的条目会被当成删掉的.
  const adoptedRef = useRef(baseline);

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
        if (!deepEqual(val, effectiveBaseline[field])) {
          patch[field] = markRemovedEntries(properties[field], adoptedRef.current[field], val); // (fork)
        }
      }
      if (Object.keys(patch).length > 0) {
        submittedRef.current = encoded;
        onSave(patch);
      }
    },
  });

  // (fork) 保存成功后, 服务端重新给的值可能和提交的不同 (凭据回来是遮蔽占位、服务端规范化写法), 也可能和保存前
  // 完全一样 (凭据保存前后都是占位, 查询结果被结构共享, 表单初值根本不变). 两种情况下表单都还是提交时的内容,
  // 对服务端基准就一直显示「有未保存的更改」. 所以保存成功时, 若表单自提交后没再改过, 就把提交的内容当作基准;
  // 之后服务端新值到达 (初值变了) 再以新值重置表单. 只在保存成功 (savedAt 变了) 后这样做, 保存失败不受影响.
  const savedBaselineRef = useRef<Record<string, unknown> | null>(null);
  const applySavedBaseline = useCallback((next: Record<string, unknown> | null) => {
    savedBaselineRef.current = next;
    setSavedBaseline(next);
  }, []);
  const currentEncoded = useCallback(() => {
    const current =
      isRecord(form.state.values) && isRecord(form.state.values[prefix])
        ? form.state.values[prefix]
        : {};
    return encodeFormBody(schema, { ...current });
  }, [form, prefix, schema]);
  useEffect(() => {
    const submitted = submittedRef.current;
    if (savedAt == null || submitted == null) return;
    submittedRef.current = null;
    adoptedRef.current = submitted;
    if (deepEqual(currentEncoded(), submitted)) applySavedBaseline(submitted);
  }, [savedAt, currentEncoded, applySavedBaseline]);
  useEffect(() => {
    const prev = savedBaselineRef.current;
    if (prev == null) return;
    if (deepEqual(currentEncoded(), prev)) form.reset(defaultValues);
    applySavedBaseline(null);
  }, [defaultValues, currentEncoded, form, applySavedBaseline]);
  useEffect(() => {
    if (deepEqual(currentEncoded(), baseline)) adoptedRef.current = baseline;
  }, [baseline, currentEncoded]);

  // 服务端逐字段错误: 只用来显示 (经 context 交给字段), 不写进表单校验, 不会锁住保存按钮;
  // 表单里任何一个值变了就整体清掉 (错误是针对上一次提交的内容).
  const [dismissed, setDismissed] = useState<Record<string, string> | undefined>();
  const shownErrors = serverErrors && serverErrors !== dismissed ? serverErrors : NO_ERRORS;
  useEffect(() => {
    if (!serverErrors || Object.keys(serverErrors).length === 0) return;
    const base = JSON.stringify(form.state.values);
    const sub = form.store.subscribe(() => {
      if (JSON.stringify(form.state.values) !== base) setDismissed(serverErrors);
    });
    return () => sub.unsubscribe();
  }, [form, serverErrors]);

  const handleReset = useCallback(() => {
    applySavedBaseline(null); // (fork) 放弃更改回到服务端的值, 不再用保存时的基准
    form.reset(defaultValues);
    adoptedRef.current = baseline;
  }, [form, defaultValues, baseline, applySavedBaseline]);

  const primaryLabel =
    submitLabel ??
    (isCreate ? t("actions.submit") : saving ? t("actions.saving") : t("actions.save"));

  const actions = (
    <form.Subscribe
      selector={(s) => {
        const current = isRecord(s.values) && isRecord(s.values[prefix]) ? s.values[prefix] : {};
        return {
          dirty: !deepEqual(encodeFormBody(schema, { ...current }), effectiveBaseline),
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
      {actions}
    </Stack>
  );
}
