/**
 * (fork) 表单与服务端值的三方合并, 以及深度合并接口用的最小补丁.
 *
 * 表单「采用」的是某一份服务端值 (`adopted`). 页面开着期间服务端值会变 (别的标签页、账号页、导入 Cookie、程序回写):
 * 没动过的项跟着新值走, 改过的项保留页面上的值; 两边都改了同一项就记一条, 好提示用户.
 */
import { isRecord } from "@/lib/utils";
import { encodeEmptyValue } from "./encode";
import { getEffectiveType, isDict, isFrozenKeys, isObject } from "./schema/guards";
import type { JSONSchemaObject } from "./schema/types";

type Dict = Record<string, unknown>;

/** Deep equality check for config values (handles primitives, arrays, objects). */
export function deepEqual(a: unknown, b: unknown): boolean {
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

const isPlain = (v: unknown): v is Dict => isRecord(v) && !Array.isArray(v);

/** 可空字段 (`anyOf: [X, null]`) 取 X; 真正的联合类型不展开. */
function unwrap(schema: unknown): JSONSchemaObject | undefined {
  if (!isPlain(schema)) return undefined;
  const value = schema as unknown as JSONSchemaObject;
  if (value.anyOf && value.anyOf.filter((s) => s.type !== "null").length > 1) return undefined;
  return getEffectiveType(value);
}

/** 有固定属性的模型 (后端按键递归合并). 没有 `properties` 的自由字典整体替换, 不算. */
function modelProps(schema: JSONSchemaObject | undefined): Record<string, unknown> | null {
  if (!schema || !isObject(schema) || !schema.properties) return null;
  return schema.properties as Record<string, unknown>;
}

function childSchema(schema: JSONSchemaObject | undefined, key: string): unknown {
  if (!schema) return undefined;
  if (isDict(schema)) return schema.additionalProperties;
  return modelProps(schema)?.[key];
}

function same(schema: unknown, a: unknown, b: unknown): boolean {
  return deepEqual(encodeEmptyValue(schema, a), encodeEmptyValue(schema, b));
}

export interface Rebased {
  value: unknown;
  /** 两边都改了的项 (从表单字段名起的路径). */
  conflicts: string[][];
}

/** `adopted` → `incoming` 是别处的改动, `adopted` → `current` 是页面上的改动. */
export function rebase(
  schema: unknown,
  adopted: unknown,
  incoming: unknown,
  current: unknown,
  path: string[] = [],
): Rebased {
  if (same(schema, current, adopted) || same(schema, current, incoming))
    return { value: incoming, conflicts: [] };
  if (same(schema, incoming, adopted)) return { value: current, conflicts: [] };
  const effective = unwrap(schema);
  const merges = effective !== undefined && (isDict(effective) || modelProps(effective) !== null);
  if (!merges || !isPlain(incoming) || !isPlain(current))
    return { value: current, conflicts: path.length > 0 ? [path] : [] };
  const before = isPlain(adopted) ? adopted : {};
  const out: Dict = {};
  const conflicts: string[][] = [];
  for (const key of new Set([
    ...Object.keys(current),
    ...Object.keys(incoming),
    ...Object.keys(before),
  ])) {
    const next = rebase(childSchema(effective, key), before[key], incoming[key], current[key], [
      ...path,
      key,
    ]);
    if (next.value !== undefined) out[key] = next.value;
    conflicts.push(...next.conflicts);
  }
  return { value: out, conflicts };
}

/**
 * 后端深度合并 (`config/manager.py::_deep_merge`) 时只需提交的部分: 模型只带改了的字段, `dict[str, 模型]` 只带改了的条目
 * (条目内同样只带改了的字段; 删掉的给 `null`), 其余 (标量、列表、标量字典) 整体替换.
 */
export function minimalPatch(schema: unknown, adopted: unknown, current: unknown): unknown {
  const effective = unwrap(schema);
  if (effective === undefined || !isPlain(adopted) || !isPlain(current)) return current;
  const entry = isDict(effective) ? unwrap(effective.additionalProperties) : undefined;
  const isEntryDict = modelProps(entry) !== null;
  if (!isEntryDict && modelProps(effective) === null) return current;
  const out: Dict = {};
  for (const [key, value] of Object.entries(current)) {
    if (!(key in adopted)) out[key] = value;
    else if (!deepEqual(adopted[key], value))
      out[key] = minimalPatch(childSchema(effective, key), adopted[key], value);
  }
  if (isEntryDict && isDict(effective) && !isFrozenKeys(effective)) {
    for (const key of Object.keys(adopted)) if (!(key in current)) out[key] = null;
  }
  return out;
}

/** 取 `path` 处的值; 中途断了就是 `undefined`. */
export function valueAt(value: unknown, path: string[]): unknown {
  return path.reduce<unknown>((node, key) => (isPlain(node) ? node[key] : undefined), value);
}
