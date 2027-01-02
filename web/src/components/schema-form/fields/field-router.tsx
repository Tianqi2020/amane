import { Alert, Box, Code, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";
import { IconAlertTriangle } from "@tabler/icons-react";
import { type ReactNode, useContext } from "react";
import { devLog } from "@/lib/dev-logger";
import { useSchemaI18n } from "../hooks";
import type { FieldVariant, JSONSchemaObject, SchemaFormInstance } from "../schema";
import {
  isArray,
  isBool,
  isDict,
  isEnum,
  isHidden,
  isLibrary,
  isModelPicker,
  isNumeric,
  isObject,
  isPath,
  isProxyExitPicker,
  isSurfsharkNodePicker, // (fork)
  isTaskModelTable, // (fork)
  isText,
  isTranscodeProfilePicker, // (fork)
} from "../schema";
import { ApplyTimingContext } from "./apply-note";
import { FieldServerErrorContext, ServerErrorsContext } from "./server-errors";
import { BoolField } from "./bool-field";
import { DictField } from "./dict-field";
import { EnumArrayField } from "./enum-array-field";
import { EnumField } from "./enum-field";
import classes from "./field-router.module.css";
import { LibraryField } from "./library-field";
import { ModelField } from "./model-field"; // (fork)
import { NumericField } from "./numeric-field";
import { ObjectArrayField } from "./object-array-field";
import { PathField } from "./path-field";
import { SimpleArrayField } from "./simple-array-field";
import { TaskModelTable } from "./task-model-table"; // (fork)
import { TextField } from "./text-field";
import { ProxyExitPicker } from "@/components/proxy-exits/proxy-exit-picker"; // (fork)
import { SurfsharkNodePicker } from "@/components/proxy-exits/surfshark-node-picker"; // (fork)
import { TranscodeProfilePicker } from "@/components/transcode/profile-picker"; // (fork)

const TAG = "FieldRouter";

interface FieldRouterProps {
  /** Form field binding path (e.g., "scraping.site_config.javdb.use_proxy") */
  name: string;
  schema: JSONSchemaObject;
  form: SchemaFormInstance;
  /**
   * Override i18n lookup path when it differs from form binding path.
   * Used by DictField to map "scraping.site_config.javdb.use_proxy" →
   * "scraping.site_config.$.use_proxy" so all dict keys share one translation.
   */
  i18nPath?: string;
  /** i18n lookup prefix: "namespace:pathPrefix" (e.g., "settings:fields", "tasks"). */
  i18nPrefix?: string;
  /**
   * Visual mode passed through to leaf field components.
   * - `default` (the default) - full chrome (label + description + wrapper).
   * - `bare` - strip chrome; container provides labeling/layout.
   *
   * Composite types (Dict / Array / Object-inline) currently ignore this
   * prop - only leaf fields apply it. Container-level variant support can
   * be added when a use case appears.
   */
  variant?: FieldVariant;
}

/** 兄弟字段的绑定路径: 与本字段同一父对象下的 `field`. */
function siblingName(name: string, field: string): string {
  const dot = name.lastIndexOf(".");
  return dot === -1 ? field : `${name.slice(0, dot)}.${field}`;
}

/**
 * 路由前处理两个 schema 扩展:
 * - `x-visible-when`: 兄弟字段取值不在列表内时不渲染 (值保持在表单里, 不随隐藏清空).
 * - `x-apply`: 经 context 交给 FieldChrome, 在说明旁标注生效时机. 嵌套字段各自重置 context.
 */
export function FieldRouter(props: FieldRouterProps) {
  const { name, schema, form } = props;
  const serverErrors = useContext(ServerErrorsContext);
  const body = (
    <ApplyTimingContext.Provider value={schema["x-apply"]}>
      <FieldServerErrorContext.Provider value={serverErrors[name]}>
        <FieldRouterBody {...props} />
      </FieldServerErrorContext.Provider>
    </ApplyTimingContext.Provider>
  );
  const when = schema["x-visible-when"];
  if (!when) return body;
  const gated = (
    <form.Field name={siblingName(name, when.field)}>
      {(field) => {
        // (fork) non_empty: 兄弟字段是非空数组才显示 (代理池的站点出口)
        const shown = when.non_empty
          ? Array.isArray(field.state.value) && field.state.value.length > 0
          : when.in.includes(String(field.state.value));
        return shown ? body : null;
      }}
    </form.Field>
  );
  // (fork) unset: 列出的兄弟字段有一个填了就不显示
  return (when.unset ?? []).reduceRight(
    (inner, sibling) => (
      <form.Field name={siblingName(name, sibling)}>
        {(field) => (isFilled(field.state.value) ? null : inner)}
      </form.Field>
    ),
    gated,
  );
}

const CORNER_SITES = "network.browser.corner_window.sites";

/** (fork) 角落小窗名单里没有 xslist 时, 在名单下面提示可以自己加. */
function CornerSitesHint({ form, children }: { form: SchemaFormInstance; children: ReactNode }) {
  const { t } = useTranslation("settings");
  return (
    <>
      {children}
      <form.Field name={CORNER_SITES}>
        {(field) => {
          const sites = field.state.value;
          if (
            !Array.isArray(sites) ||
            sites.some((s) => String(s).trim().toLowerCase() === "xslist")
          ) {
            return null;
          }
          return (
            <Text size="xs" c="dimmed">
              {t("cornerXslistHint")}
            </Text>
          );
        }}
      </form.Field>
    </>
  );
}

/** (fork) 设置项算不算「填了」: 非空字符串、非空对象 / 数组. */
function isFilled(value: unknown): boolean {
  if (typeof value === "string") return value.trim() !== "";
  return typeof value === "object" && value !== null && Object.keys(value).length > 0;
}

function FieldRouterBody({
  name,
  schema,
  form,
  i18nPath,
  i18nPrefix = "settings:fields",
  variant,
}: FieldRouterProps) {
  const { t } = useTranslation("common"); // (fork)
  const effectiveI18nPath = i18nPath ?? name;
  const { label, description } = useSchemaI18n(effectiveI18nPath, schema, i18nPrefix);
  const basic = {
    name,
    label,
    description,
    form,
    i18nPath: effectiveI18nPath,
    i18nPrefix,
    variant,
  };

  if (isHidden(schema)) {
    devLog.debug(TAG, `Skip hidden field: ${name}`);
    return null;
  }

  if (isModelPicker(schema)) {
    // (fork) 模型名: 可选「最新 Opus」等
    devLog.info(TAG, `→ ModelField: ${name}`);
    return <ModelField schema={schema} {...basic} />;
  }

  if (isTaskModelTable(schema)) {
    // (fork) 各项大模型任务用的模型
    devLog.info(TAG, `→ TaskModelTable: ${name}`);
    return <TaskModelTable schema={schema} {...basic} />;
  }

  if (isSurfsharkNodePicker(schema)) {
    // (fork) Surfshark 节点
    devLog.info(TAG, `→ SurfsharkNodePicker: ${name}`);
    return <SurfsharkNodePicker schema={schema} {...basic} />;
  }

  if (isTranscodeProfilePicker(schema)) {
    // (fork) 画质档位
    devLog.info(TAG, `→ TranscodeProfilePicker: ${name}`);
    return <TranscodeProfilePicker schema={schema} {...basic} />;
  }

  if (isText(schema)) {
    devLog.info(TAG, `→ TextField: ${name}`);
    return <TextField schema={schema} {...basic} />;
  }

  if (isPath(schema)) {
    devLog.info(TAG, `→ PathField: ${name}`);
    return <PathField schema={schema} {...basic} />;
  }

  if (isLibrary(schema)) {
    devLog.info(TAG, `→ LibraryField: ${name}`);
    return <LibraryField schema={schema} {...basic} />;
  }

  if (isBool(schema)) {
    devLog.info(TAG, `→ BoolField: ${name}`);
    return <BoolField schema={schema} {...basic} />;
  }

  if (isEnum(schema)) {
    devLog.info(TAG, `→ EnumField: ${name}`);
    return <EnumField schema={schema} {...basic} />;
  }

  if (isNumeric(schema)) {
    devLog.info(TAG, `→ NumericField: ${name}`);
    return <NumericField schema={schema} {...basic} />;
  }

  if (isDict(schema)) {
    devLog.info(TAG, `→ DictField: ${name}`);
    return <DictField schema={schema} valueSchema={schema.additionalProperties} {...basic} />;
  }

  if (isObject(schema)) {
    const properties = schema.properties ?? {};
    if (Object.keys(properties).length === 0) {
      devLog.debug(TAG, `Skip empty object: ${name}`);
      return null;
    }
    devLog.info(TAG, `→ Object (inline children): ${name}`, { keys: Object.keys(properties) });
    return (
      <Box
        className={classes.nest}
        py="xs"
        style={{ borderLeft: "2px solid var(--mantine-color-default-border)" }}
      >
        {schema.title && (
          <Text size="sm" fw={500} mb="xs">
            {label}
          </Text>
        )}
        {Object.entries(properties).map(([key, fieldSchema]) => (
          // (fork) 标出设置路径, 供搜索结果跳过来
          <Box key={key} data-setting-path={`${name}.${key}`}>
            <FieldRouter
              name={`${name}.${key}`}
              schema={fieldSchema}
              form={form}
              i18nPath={`${effectiveI18nPath}.${key}`}
              i18nPrefix={i18nPrefix}
            />
          </Box>
        ))}
      </Box>
    );
  }

  if (isProxyExitPicker(schema)) {
    // (fork) 代理池: 站点的出口列表
    devLog.info(TAG, `→ ProxyExitPicker: ${name}`);
    return <ProxyExitPicker schema={schema} {...basic} />;
  }

  if (isArray(schema)) {
    const itemSchema = schema.items;
    if (!itemSchema) {
      devLog.debug(TAG, `Skip empty array: ${name}`);
      return null;
    }
    // i18nPath 加 `.$,` 表示 array item 层级, 与 DictField 行为一致.
    const itemBasic = { ...basic, i18nPath: `${effectiveI18nPath}.$` };
    if (isEnum(itemSchema)) {
      devLog.info(TAG, `→ EnumArrayField: ${name}`);
      return <EnumArrayField schema={schema} itemSchema={itemSchema} {...itemBasic} />;
    }
    if (isObject(itemSchema) && itemSchema.properties) {
      devLog.info(TAG, `→ ObjectArrayField: ${name}`);
      return <ObjectArrayField schema={schema} itemSchema={itemSchema} {...itemBasic} />;
    }
    devLog.info(TAG, `→ SimpleArrayField: ${name}`);
    const list = <SimpleArrayField schema={schema} itemSchema={itemSchema} {...itemBasic} />;
    // (fork) 用户改过的角落小窗名单不自动加 xslist, 在这一栏下面提示
    return name === CORNER_SITES ? <CornerSitesHint form={form}>{list}</CornerSitesHint> : list;
  }

  // 不支持的类型 - 界面警告 + 控制台调试
  devLog.warn(TAG, `Unsupported schema type for "${name}":`, schema);
  return (
    <Alert
      color="yellow"
      variant="light"
      icon={<IconAlertTriangle size={16} />}
      title={t("form.unsupportedField")}
    >
      <Text size="sm" mb={4}>
        <Code>{name}</Code>
      </Text>
      <Code block style={{ maxHeight: 96, overflow: "auto" }}>
        {JSON.stringify(schema, null, 2)}
      </Code>
    </Alert>
  );
}
