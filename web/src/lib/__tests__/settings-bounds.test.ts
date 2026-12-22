import { describe, expect, it } from "vitest";

import * as schemas from "@/client/schemas.gen";
import {
  createSchemaValidator,
  getEffectiveType,
  type JSONSchemaObject,
  resolveSchema,
} from "@/components/schema-form/schema";

/**
 * (fork) 设置页每个带约束的字段, 前端表单校验都要和后端声明的边界一致: 边界值本身放行, 越过一步拒绝,
 * 拒绝时给出对应约束的提示. 字段取自生成的设置 schema (与 GET /config/schema 同源), 新增字段自动纳入.
 * 浏览器测试只在设置页点每种字段类型的一个代表, 边界值在这里逐字段测.
 */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function asSchema(value: unknown): JSONSchemaObject {
  if (!isRecord(value)) throw new Error("不是 schema 对象");
  // 生成的 schema 常量与 JSONSchemaObject 结构一致, 只是带 readonly; 在这里统一收窄一次.
  return value as JSONSchemaObject;
}

/** `$ref` 写作 `#/components/schemas/<名>`; schemas.gen 的导出名是 `<名>Schema`. */
const root = asSchema({
  components: {
    schemas: Object.fromEntries(
      Object.entries(schemas).map(([name, schema]) => [name.replace(/Schema$/, ""), schema]),
    ),
  },
});
const hot = resolveSchema(asSchema(schemas.HotSettingsSchema), root);

interface FieldCase {
  section: string;
  field: string;
  value: unknown;
  /** 期望的提示 (i18n 键); null 为应当放行. */
  error: string | null;
}

/** 联合类型里不是每个成员都声明 enum, 统一从这里取. */
function enumOf(schema: JSONSchemaObject): unknown[] {
  const value = Object.entries(schema).find(([key]) => key === "enum")?.[1];
  return Array.isArray(value) ? value : [];
}

const NOT_AN_OPTION = "__不在选项里__";

function numberCases(schema: JSONSchemaObject): { value: number; error: string | null }[] {
  const s = getEffectiveType(schema);
  const step = s.type === "integer" ? 1 : 0.001;
  const out: { value: number; error: string | null }[] = [];
  if (typeof s.minimum === "number") {
    out.push({ value: s.minimum, error: null }, { value: s.minimum - step, error: "minimum" });
  }
  if (typeof s.maximum === "number") {
    out.push({ value: s.maximum, error: null }, { value: s.maximum + step, error: "maximum" });
  }
  if (typeof s.exclusiveMinimum === "number") {
    out.push({ value: s.exclusiveMinimum, error: "exclusiveMinimum" });
  }
  if (typeof s.exclusiveMaximum === "number") {
    out.push({ value: s.exclusiveMaximum, error: "exclusiveMaximum" });
  }
  if (s.type === "integer" && out.length > 0) {
    const base = out[0]?.value ?? 0;
    out.push({ value: base + 0.5, error: "type" });
  }
  return out;
}

function stringCases(schema: JSONSchemaObject): { value: string; error: string | null }[] {
  const s = getEffectiveType(schema);
  const out: { value: string; error: string | null }[] = [];
  // 带 pattern 的字段挑一个合格的字符来凑长度 (多字节字符按一个字计), 凑不出就不测长度.
  const pattern = typeof s.pattern === "string" ? new RegExp(s.pattern, "u") : undefined;
  const filler = ["あ", "a", "1"].find(
    (ch) => pattern === undefined || pattern.test(ch.repeat(Math.max(s.minLength ?? 1, 1))),
  );
  if (filler !== undefined && typeof s.maxLength === "number") {
    out.push({ value: filler.repeat(s.maxLength), error: null });
    out.push({ value: filler.repeat(s.maxLength + 1), error: "maxLength" });
  }
  if (filler !== undefined && typeof s.minLength === "number" && s.minLength > 0) {
    out.push({ value: filler.repeat(s.minLength - 1), error: "minLength" });
  }
  const options = enumOf(s);
  if (options.length > 0) {
    const first = options[0];
    out.push({ value: String(first), error: null }, { value: NOT_AN_OPTION, error: "enum" });
  }
  return out;
}

function arrayCases(schema: JSONSchemaObject): { value: unknown[]; error: string | null }[] {
  const s = getEffectiveType(schema);
  const out: { value: unknown[]; error: string | null }[] = [];
  const items = isRecord(s.items) ? asSchema(s.items) : undefined;
  const sample: unknown = items === undefined ? "x" : (enumOf(items)[0] ?? items.default);
  if (typeof s.minItems === "number" && s.minItems > 0 && sample !== undefined) {
    out.push({ value: Array.from({ length: s.minItems - 1 }, () => sample), error: "minItems" });
  }
  if (typeof s.maxItems === "number" && sample !== undefined) {
    out.push({ value: Array.from({ length: s.maxItems + 1 }, () => sample), error: "maxItems" });
  }
  return out;
}

function casesOf(section: string, field: string, schema: JSONSchemaObject): FieldCase[] {
  const type = getEffectiveType(schema).type;
  const raw =
    type === "integer" || type === "number"
      ? numberCases(schema)
      : type === "string"
        ? stringCases(schema)
        : type === "array"
          ? arrayCases(schema)
          : [];
  return raw.map((c) => ({ section, field, value: c.value, error: c.error }));
}

const sections = Object.entries(hot.properties ?? {}).flatMap(([section, value]) => {
  const sectionSchema = isRecord(value) ? asSchema(value) : undefined;
  const properties = sectionSchema?.properties;
  if (properties === undefined) return [];
  const fields = Object.fromEntries(
    Object.entries(properties).flatMap(([key, field]) =>
      isRecord(field) ? [[key, asSchema(field)] as const] : [],
    ),
  );
  return [{ section, fields }];
});

const cases = sections.flatMap(({ section, fields }) =>
  Object.entries(fields).flatMap(([field, schema]) => casesOf(section, field, schema)),
);

/** i18n 函数换成「原样返回键」, 断言提示用的是哪条约束的文案. */
const keyOnly = (key: string) => key;

describe("设置字段的前端边界校验", () => {
  it("覆盖到足够多的字段 (设置 schema 解析失败时这里先报)", () => {
    expect(sections.length).toBeGreaterThan(10);
    expect(new Set(cases.map((c) => `${c.section}.${c.field}`)).size).toBeGreaterThan(50);
  });

  const validators = new Map(
    sections.map(({ section, fields }) => [
      section,
      createSchemaValidator(section, fields, keyOnly),
    ]),
  );

  it.each(
    cases.map((c) => [`${c.section}.${c.field} = ${JSON.stringify(c.value).slice(0, 40)}`, c]),
  )("%s", (_name, c) => {
    const validate = validators.get(c.section);
    if (validate === undefined) throw new Error(`没有 ${c.section} 的校验器`);
    const result = validate({ value: { [c.section]: { [c.field]: c.value } } });
    const message = result?.fields[`${c.section}.${c.field}`];
    if (c.error === null) {
      expect(message, "边界值本身应当放行").toBeUndefined();
    } else {
      expect(message, `越界应当提示 ${c.error}`).toBe(`common:validation.${c.error}`);
    }
  });

  it.each([
    ["null 当作未设置, 可空字段不报错", null],
    ["缺省值不报错", undefined],
  ])("%s", (_name, value) => {
    for (const { section, fields } of sections) {
      const validate = createSchemaValidator(section, fields, keyOnly);
      const nullable = Object.entries(fields).filter(
        ([, schema]) => schema.nullable === true || schema.anyOf?.some((s) => s.type === "null"),
      );
      const body = Object.fromEntries(nullable.map(([key]) => [key, value]));
      expect(validate({ value: { [section]: body } })).toBeUndefined();
    }
  });
});
