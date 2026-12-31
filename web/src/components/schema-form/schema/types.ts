/**
 * Extended JSON Schema types for Amane with x-* extensions.
 * Uses discriminated unions with per-type extensions.
 */

// ==================== Extension interfaces ====================

/** Widget types supported by the schema form system */
export type AmaneWidget = "PathPicker" | "LibraryPicker" | string;

/** 设置改动的生效时机; 取值与后端 `config/manager.py::ApplyTiming` 一致. */
export type AmaneApplyTiming = "restart" | "next_import" | "new_items";

/** 同一对象内兄弟字段 `field` 的取值属于 `in` 时才显示本字段. */
export interface AmaneVisibleWhen {
  field: string;
  in: string[];
  /** (fork) 代理池: 为 true 时改为「兄弟字段是非空数组才显示」, 忽略 `in`. */
  non_empty?: boolean;
  /** (fork) 另外要求这些兄弟字段都没填 (空串、空对象、没有值), 否则不显示. */
  unset?: string[];
}

export interface AmaneBaseExtensions {
  "x-widget"?: AmaneWidget;
  "x-hidden"?: boolean;
  /**
   * 凭据字段 (后端 `config/secrets.py`). `true`: 服务端不回传原值, 已设置时值是 `SECRET_PLACEHOLDER`,
   * 前端显示「已设置」, 留空 = 不改; `"dsn"` / `"url"`: 只遮蔽地址里的密码 / userinfo, 其余照常显示; `"by-key"`: 自由格式字典里键名像密钥的值被遮蔽.
   */
  "x-secret"?: boolean | "dsn" | "url" | "by-key" | "env" | "args";
  /**
   * 该密钥是发往哪个地址的: 不带 `/` 的是兄弟字段 (改了地址就必须重新输入密钥, 后端也会拒绝只改地址的提交);
   * `/` 开头的是从设置根算起的跨段路径 (如 `/network.browser.solver_url`), 由目标字段上的 `x-rebind-confirm` 处理.
   */
  "x-secret-bound-to"?: string | string[];
  /** 改了这个地址时, 已保存的凭据 (站点 cookie / 代理密码等) 会发往新地址: 保存前须确认, 请求带 `_confirm_rebind`. */
  "x-rebind-confirm"?: boolean;
  "x-readonly"?: boolean;
  /**
   * 在 dict 上下文中, 仅当 key 匹配时显示此子字段
   * @example "x-visible-keys": ["title", "plot"] → 仅在这些 key 下渲染
   */
  "x-visible-keys"?: string[];
  /** 在指定 key 下隐藏此子字段 */
  "x-hidden-keys"?: string[];
  /** 在字段说明旁标注改动何时生效 (需重启 / 下次导入 / 只影响之后新处理的影片). */
  "x-apply"?: AmaneApplyTiming;
  /** 按兄弟字段的取值显示或隐藏本字段, 隐藏时值保持不变. */
  "x-visible-when"?: AmaneVisibleWhen;
}

/** 仅用于 type: "string" (非 enum, 非 path) */
export interface AmaneTextExtensions extends AmaneBaseExtensions {
  /** 多行文本框 (rows=8); 顶层字段与 dict 值共用同一控制符. */
  "x-long"?: boolean;
  /** (fork) 备用型号 (x-widget: "ModelPicker"): 同一段设置里主用型号的字段名. */
  "x-fallback-of"?: string;
}

/** 仅用于 x-widget: "PathPicker" 的 string 字段 */
export interface AmanePathExtensions extends AmaneBaseExtensions {
  "x-widget": "PathPicker";
  /** file 只选文件; directory 只选目录; mixed 均可 */
  "x-path-type"?: "file" | "directory" | "mixed";
}

/** 仅用于有 enum 的字段 */
export interface AmaneEnumExtensions extends AmaneBaseExtensions {
  /** 与 enum 数组一一对应 */
  "x-show-names"?: string[];
  /** toggle/radio, 适合 ≤5 项 */
  "x-simple"?: boolean;
}

/** 仅用于 type: "array" */
export interface AmaneArrayExtensions extends AmaneBaseExtensions {
  /** 显示拖拽手柄, 可调整顺序 */
  "x-ordered"?: boolean;
  /** (fork) 出口选择器 (x-widget: "ProxyExitPicker"): 在这些 dict key 下只能选一个出口, 不提供「池里全部可用出口」(账号站一个账号固定一个出口) */
  "x-single-keys"?: string[];
  /** (fork) 出口选择器: 不论在哪个 key 下都只能选一个 (其他账号各自固定的出口) */
  "x-single"?: boolean;
  /** 固定高度滚动, 不自由换行铺开. */
  "x-long"?: boolean;
}

/** 仅用于 type: "object" */
export interface AmaneObjectExtensions extends AmaneBaseExtensions {
  /** 禁止增删项, 仅修改已有值; key 集合由 propertyNames.enum 定义. */
  "x-frozen-keys"?: boolean;
  /** (fork) dict[str, 模型] 的条目可以改名; 新增的条目先填上各项的缺省值. */
  "x-renamable"?: boolean;
  /** 每个 key 的分类标签 (键 -> 标签), 标签页上方按标签筛选; 只在键固定的字典上生效. */
  "x-key-tags"?: Record<string, string[]>;
  /** 标签分组与显示顺序: 每组一行, 组内多选取并集, 组与组之间取交集. 用列表保住组的先后. */
  "x-key-tag-groups"?: { group: string; tags: string[] }[];
}

// ==================== Base schema type ====================

type Discriminator = {
  // value -> type ref
  mapping: Record<string, string>;
  // field name
  propertyName: string;
};

/**
 * Base schema - includes all JSON Schema + Amane extension fields as optional.
 * Internal references use JSONSchemaObject (object-only) for ergonomic access,
 * except additionalProperties which allows boolean per JSON Schema spec.
 */
type BaseJSONSchema = {
  // JSON Schema metadata
  $id?: string;
  $comment?: string;
  $schema?: string;
  $defs?: Record<string, JSONSchemaObject>;
  title?: string;
  description?: string;
  deprecated?: boolean;
  readOnly?: boolean;
  writeOnly?: boolean;
  nullable?: boolean;
  default?: unknown;
  /** 把字段值固定为某个常量, 通常用于 discriminated union 的判别字段 */
  const?: unknown;
  discriminator?: Discriminator;
  // Composition
  anyOf?: JSONSchemaObject[];
  oneOf?: JSONSchemaObject[];
  allOf?: JSONSchemaObject[];
  $ref?: string;
  // String constraints
  format?: string;
  minLength?: number;
  maxLength?: number;
  pattern?: string;
  // Numeric constraints
  minimum?: number;
  maximum?: number;
  exclusiveMinimum?: number;
  exclusiveMaximum?: number;
  multipleOf?: number;
  // Array constraints
  items?: JSONSchemaObject;
  minItems?: number;
  maxItems?: number;
  uniqueItems?: boolean;
  // Object constraints
  properties?: Record<string, JSONSchemaObject>;
  propertyNames?: JSONSchemaObject;
  required?: string[];
} & AmaneBaseExtensions;

// ==================== Per-type schemas ====================

export type NullJSONSchema = BaseJSONSchema & {
  type: "null";
  default?: null;
};

export type BooleanJSONSchema = BaseJSONSchema & {
  type: "boolean";
  default?: boolean;
};

/** Numeric field without enum */
export type NumericJSONSchema = BaseJSONSchema & {
  type: "number" | "integer";
  default?: number;
};

/** Numeric field with enum constraint */
export type NumericEnumJSONSchema = BaseJSONSchema & {
  type: "number" | "integer";
  enum: number[];
  default?: number;
} & AmaneEnumExtensions;

/** Text (string) field - no enum, no PathPicker widget */
export type TextJSONSchema = BaseJSONSchema & {
  type: "string";
  "x-widget"?: Exclude<AmaneWidget, "PathPicker">;
  default?: string;
} & AmaneTextExtensions;

/** Text field with enum constraint */
export type TextEnumJSONSchema = BaseJSONSchema & {
  type: "string";
  enum: string[];
  default?: string;
} & AmaneEnumExtensions;

/** Path picker field - string with x-widget: "PathPicker" */
export type PathJSONSchema = BaseJSONSchema & {
  type: "string";
  default?: string;
} & AmanePathExtensions;

/** Library picker field - integer with x-widget: "LibraryPicker" */
export type LibraryJSONSchema = BaseJSONSchema & {
  type: "integer";
  "x-widget": "LibraryPicker";
  default?: number;
};

/** Array field */
export type ArrayJSONSchema = BaseJSONSchema & {
  type: "array";
  items?: JSONSchemaObject;
  default?: unknown[];
} & AmaneArrayExtensions;

/** Object field with known properties */
export type ObjectJSONSchema = BaseJSONSchema & {
  type: "object";
  properties?: Record<string, JSONSchemaObject>;
  default?: Record<string, unknown>;
};

/** Dict/map field - object with required additionalProperties (schema object) */
export type DictJSONSchema = BaseJSONSchema & {
  type: "object";
  additionalProperties: JSONSchemaObject;
  properties?: Record<string, JSONSchemaObject>;
  default?: Record<string, unknown>;
} & AmaneObjectExtensions;

/** Composed schema - anyOf/oneOf/allOf/$ref, type field is optional */
export type ComposedJSONSchema = BaseJSONSchema & {
  type?: string;
};

// ==================== Main union types ====================

/**
 * Object-only schema type - excludes boolean shorthand.
 * Used in component props and most internal positions where schemas
 * are always resolved objects.
 */
export type JSONSchemaObject =
  | NullJSONSchema
  | BooleanJSONSchema
  | NumericJSONSchema
  | NumericEnumJSONSchema
  | TextJSONSchema
  | TextEnumJSONSchema
  | PathJSONSchema
  | LibraryJSONSchema
  | ArrayJSONSchema
  | ObjectJSONSchema
  | DictJSONSchema
  | ComposedJSONSchema;

/**
 * Full Amane JSON Schema type - includes boolean shorthand per JSON Schema spec.
 * Boolean schemas (`true` = accept all, `false` = reject all) are valid in positions
 * like additionalProperties. Components use JSONSchemaObject instead.
 */
export type JSONSchema = boolean | JSONSchemaObject;

export type EnumSchema = TextEnumJSONSchema | NumericEnumJSONSchema;

// ==================== Form instance type ====================

/** Typed wrapper for TanStack Form instance used throughout schema-form fields. */
export interface SchemaFormInstance {
  Field: React.ComponentType<{
    name: string;
    children: (field: import("@tanstack/react-form").AnyFieldApi) => React.ReactNode;
  }>;
}

// ==================== Field props ====================

/**
 * Visual rendering mode for a field.
 *
 * - `default` - full chrome: label + description + outer container (used in
 *   settings pages, the main use case).
 * - `bare` - strip chrome, render only the input control. The caller takes
 *   responsibility for layout/labeling. Used inside collection containers
 *   (DictField KV row, future table cell editor, etc.).
 *
 * Variant only governs chrome. Schema-driven behavior - multiline text,
 * nullable Clear button, enum toggle/select switching - is unaffected by
 * variant. If a real conflict arises, expose a focused prop for that case.
 */
export type FieldVariant = "default" | "bare";

export interface FieldProps<S extends JSONSchemaObject = JSONSchemaObject> {
  name: string;
  schema: S;
  label: string;
  description?: string;
  form: SchemaFormInstance;
  /** i18n lookup path (may differ from form binding `name` in dict contexts). */
  i18nPath: string;
  /** i18n lookup prefix: "namespace:pathPrefix" (e.g., "settings:fields", "tasks"). */
  i18nPrefix: string;
  /** Visual mode (see FieldVariant). Defaults to "default". */
  variant?: FieldVariant;
}

export interface ArrayFieldProps<IS extends JSONSchemaObject> extends FieldProps<ArrayJSONSchema> {
  itemSchema: IS;
}

export interface DictFieldProps<
  VS extends JSONSchemaObject = JSONSchemaObject,
> extends FieldProps<DictJSONSchema> {
  valueSchema: VS;
}
