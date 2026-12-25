import { getEffectiveType, isDict, isFrozenKeys, isNullable, isObject } from "./schema/guards";
import type { JSONSchemaObject } from "./schema/types";

/** OpenAPI / JSON Schema 对象 (含 hey-api `as const` 生成物). */
export type FormValueSchema = {
  readonly properties?: Readonly<Record<string, unknown>>;
};

function isSchemaObject(value: unknown): value is JSONSchemaObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * 可增减 key 的 dict 里, 空值条目与缺席等价 (后端 field_priority / field_blacklist 同样剥离).
 * 不把 `""` / `0` / `false` 当空 — 那些可以是合法标量.
 */
export function isEmptyDictValue(value: unknown): boolean {
  if (value == null) return true;
  if (Array.isArray(value)) return value.length === 0;
  if (isSchemaObject(value)) return Object.keys(value).length === 0;
  return false;
}

/**
 * 按 **列/Create schema** 把表单空值编成 API 值. 不要对着 PATCH partial schema 编码
 * (create_partial_model 会把非空列也标成 T|null, 空 glob 会被编成 JSON null).
 *
 * - 键值为 `undefined`: 省略 (调用方不应写入 body)
 * - 空串 + 可空 string: `null`
 * - 空串 + 非空 string: `""`
 * - 空数组 / `null` 落到非空 array: `[]`
 * - 可空字段上的 `null`: 保持 `null`
 * - 可增减 key 的 dict: 丢弃空值条目; `x-frozen-keys` 保留全部 key
 */
export function encodeEmptyValue(schema: unknown, value: undefined): undefined;
export function encodeEmptyValue(schema: unknown, value: string): string | null;
export function encodeEmptyValue<T>(schema: unknown, value: T): T;
export function encodeEmptyValue(schema: unknown, value: unknown): unknown {
  if (value === undefined) {
    return undefined;
  }
  const field = isSchemaObject(schema) ? schema : undefined;
  if (typeof value === "string" && value.trim() === "") {
    return field != null && isNullable(field) ? null : "";
  }
  if (value === null && field != null) {
    const effective = getEffectiveType(field);
    if (effective.type === "array" && !isNullable(field)) {
      return [];
    }
  }
  if (field != null && isDict(field) && isSchemaObject(value)) {
    const valueSchema = field.additionalProperties;
    const frozen = isFrozenKeys(field);
    const out: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value)) {
      const encoded = encodeEmptyValue(valueSchema, entry);
      if (!frozen && isEmptyDictValue(encoded)) continue;
      out[key] = encoded;
    }
    return out;
  }
  return value;
}

/**
 * (fork) `dict[str, 模型]` 的条目后端按键合并, 补丁里省略的条目会保留; 要删掉的条目必须明确给 `null`.
 * 对照 `before` 给 `after` 补上删掉的条目 (嵌套的也补). 值是标量 / 列表的 dict 后端整体替换, 不需要.
 */
export function markRemovedEntries(schema: unknown, before: unknown, after: unknown): unknown {
  if (!isSchemaObject(schema) || !isSchemaObject(before) || !isSchemaObject(after)) return after;
  const old = before as Record<string, unknown>;
  const next: Record<string, unknown> = { ...(after as Record<string, unknown>) };
  if (isDict(schema)) {
    const entry = schema.additionalProperties;
    if (!isSchemaObject(entry) || !isObject(entry)) return after;
    for (const key of Object.keys(next)) next[key] = markRemovedEntries(entry, old[key], next[key]);
    if (!isFrozenKeys(schema)) {
      for (const key of Object.keys(old)) if (!(key in next)) next[key] = null;
    }
    return next;
  }
  for (const [key, field] of Object.entries(schema.properties ?? {})) {
    if (key in next) next[key] = markRemovedEntries(field, old[key], next[key]);
  }
  return next;
}

/** 逐字段 `encodeEmptyValue`; `undefined` 键不出现在结果里. */
export function encodeFormBody(
  schema: FormValueSchema,
  values: Record<string, unknown>,
): Record<string, unknown> {
  const props = schema.properties ?? {};
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(values)) {
    if (value === undefined) {
      continue;
    }
    out[key] = encodeEmptyValue(props[key], value);
  }
  return out;
}
