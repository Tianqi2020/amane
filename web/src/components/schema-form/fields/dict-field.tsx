import { Box, Group, Paper, ScrollArea, Select, Stack, Tabs, Text, TextInput } from "@mantine/core";
import { IconPlus, IconTrash } from "@tabler/icons-react";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useContext, useRef, useState, type FocusEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { isEmptyDictValue } from "../encode";
import { useDictKeyI18n, useDictTagI18n } from "../hooks";
import type { DictFieldProps, JSONSchemaObject } from "../schema";
import {
  isArray,
  isEnum,
  isFrozenKeys,
  isObject,
  isSimpleScalar,
  isVisibleForKey,
} from "../schema";
import { entryErrors } from "../schema/validation"; // (fork)
import { fieldError } from "./field-error"; // (fork)
import { ServerErrorsContext } from "./server-errors"; // (fork)
import classes from "./dict-field.module.css";
import { asDict, DictEntryScope, dictEntryForm } from "./dict-entry-form";
import { DictKeyTagFilter, filterKeysByTags, type KeyTagSelection } from "./dict-key-tag-filter";
import { DictKeyName } from "./dict-key-name"; // (fork)
import { DictKeyPicker, filterKeys } from "./dict-key-picker"; // (fork)
import { DictTable, isTableDictValue } from "./dict-table";
import { SiteCookiePanel } from "@/components/site-cookie/site-cookie-panel";
import { FieldRouter } from "./field-router";
import { focusWithin, useSettingsFocus } from "@/components/settings-layout/settings-focus"; // (fork)
import { EmptyState } from "@/components/common/empty-state";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { toneColor } from "@/lib/ui-colors"; // (fork)

/** 站点设置字典的绑定路径: 每个站点条目下附加 Cookie 导入区. */
const SITE_CONFIG_PATH = "scraping.site_config";

/** (fork) 对象 schema 各项的缺省值. */
function propertyDefaults(schema: JSONSchemaObject): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(schema.properties ?? {}).flatMap(([key, field]) =>
      "default" in field ? [[key, field.default]] : [],
    ),
  );
}

export function DictField({
  name,
  label,
  description,
  valueSchema,
  schema,
  form,
  i18nPath,
  i18nPrefix,
}: DictFieldProps<JSONSchemaObject>) {
  const readonly = schema["x-readonly"] ?? false;
  const frozenKeys = isFrozenKeys(schema);
  const canModifyKeys = !readonly && !frozenKeys;
  const renamable = canModifyKeys && schema["x-renamable"] === true; // (fork)
  const getKeyLabel = useDictKeyI18n(i18nPath, i18nPrefix);
  const { tagLabel, groupLabel } = useDictTagI18n(i18nPath, i18nPrefix);
  const { t: tc } = useTranslation("common"); // (fork) 占位与空态文案走 i18n
  const serverErrors = useContext(ServerErrorsContext); // (fork)
  // Simple scalar values (str/number/enum/bool/path) render as a compact KV
  // list with a scrollbar; complex values (object/array/dict/multiline)
  // continue to use the tabbed layout.
  const simpleMode = isSimpleScalar(valueSchema);
  // 键固定且值是一组单行标量属性: 渲染成表格 (行 = key, 列 = 属性), 如 nfo.tags.
  const tableSchema = frozenKeys && isTableDictValue(valueSchema) ? valueSchema : null;

  const [newKey, setNewKey] = useState("");
  const [activeTab, setActiveTab] = useState("");
  // 键固定的字典带 `x-key-tags` 时, 标签页上方按分类筛选 (如站点配置按用途 / 类型).
  const keyTags = frozenKeys ? schema["x-key-tags"] : undefined;
  const keyTagGroups = keyTags ? schema["x-key-tag-groups"] : undefined;
  const [tagSelection, setTagSelection] = useState<KeyTagSelection>({});
  // (fork) 清单里的搜索词; 从搜索结果跳到某一条时直接选中它.
  const [keyTerm, setKeyTerm] = useState("");
  const focusRest = focusWithin(useSettingsFocus(), name);
  const focusKey = keyTags
    ? Object.keys(keyTags).find((key) => focusRest === key || focusRest?.startsWith(`${key}.`))
    : undefined;
  const [seenFocus, setSeenFocus] = useState<string | null>(null);
  if (seenFocus !== focusRest) {
    setSeenFocus(focusRest);
    if (focusKey !== undefined) {
      setActiveTab(focusKey);
      setTagSelection({});
      setKeyTerm("");
    }
  }
  // 标题栏滚轮不得切换条目 (部分浏览器把 tablist 当 radio group).
  const ignoreWheelTabChange = useRef(false);
  const ignoreWheelTabTimer = useRef(0);

  const keyEnum =
    schema.propertyNames && isEnum(schema.propertyNames) ? schema.propertyNames.enum : null;

  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => {
        const dictValue = asDict(field.state.value);
        const allKeys = Object.keys(dictValue);
        const entries = allKeys.map((k) => [k, dictValue[k]] as const);
        const taggedKeys =
          keyTags && keyTagGroups ? filterKeysByTags(allKeys, keyTags, tagSelection) : allKeys;
        const tabKeys = keyTags ? filterKeys(taggedKeys, getKeyLabel, keyTerm) : taggedKeys; // (fork)
        const tabEntries = entries.filter(([k]) => tabKeys.includes(k));
        const resolvedTab = tabKeys.includes(activeTab) ? activeTab : (tabKeys[0] ?? "");

        /**
         * 条目失焦且值仍为空时删除该 key.
         *
         * 空值条目在编码阶段已按缺席处理 (`encodeEmptyValue`); 输入过程中的空值只是中间态,
         * 就地删除会连同控件卸载, 用户无法清空后重新输入. `x-frozen-keys` 的空值必须保留.
         */
        const pruneEmptyEntry = (key: string) => {
          if (!canModifyKeys) return;
          const latest = asDict(field.state.value);
          if (!(key in latest) || !isEmptyDictValue(latest[key])) return;
          const rest = { ...latest };
          delete rest[key];
          field.handleChange(rest);
        };

        /** 焦点移出条目才算失焦; 在条目内部控件之间移动不删除. */
        const handleEntryBlur = (key: string, event: FocusEvent<HTMLDivElement>) => {
          const next = event.relatedTarget;
          if (next instanceof Node && event.currentTarget.contains(next)) return;
          pruneEmptyEntry(key);
        };

        const handleAdd = () => {
          const added = renamable ? newKey.trim() : newKey; // (fork)
          if (!newKey.trim() || added in dictValue) return;

          const defaultValue =
            "default" in valueSchema
              ? valueSchema.default
              : renamable && isObject(valueSchema)
                ? propertyDefaults(valueSchema) // (fork) 一项没改的新条目不能当空条目丢掉
                : valueSchema.type === "object"
                  ? {}
                  : valueSchema.type === "array"
                    ? []
                    : null;

          field.handleChange({ ...dictValue, [added]: defaultValue });
          if (!simpleMode) setActiveTab(added);
          setNewKey("");
        };

        const handleRemove = (key: string) => {
          const newDict = { ...dictValue };
          delete newDict[key];
          field.handleChange(newDict);
          if (!simpleMode && activeTab === key) {
            const remaining = Object.keys(newDict);
            setActiveTab(remaining.length > 0 ? remaining[0] : "");
          }
        };

        // (fork) 改名保留条目的内容与次序.
        const handleRename = (key: string, next: string) => {
          const latest = asDict(field.state.value);
          if (next in latest) return;
          field.handleChange(
            Object.fromEntries(
              Object.entries(latest).map(([k, value]) => [k === key ? next : k, value]),
            ),
          );
          setActiveTab(next);
        };

        // (fork) 条目里各项的错误: 服务端的是 `字典.条目.项`, 条目内的控件只认项名, 这里换成它认的键.
        const invalid = entryErrors(schema, dictValue, (key, opts) =>
          String(tc(key as never, opts as never)),
        );
        const errorsOf = (key: string): Record<string, string> => {
          const under = `${name}.${key}.`;
          const found = Object.entries(serverErrors)
            .filter(([path]) => path.startsWith(under))
            .map(([path, message]) => [path.slice(under.length), message] as const);
          const local = Object.entries(invalid)
            .filter(([path]) => path.startsWith(`${key}.`))
            .map(([path, message]) => [path.slice(key.length + 1), message] as const);
          return Object.fromEntries([...found, ...local]);
        };
        const ownError = serverErrors[name] ?? fieldError(field);
        const duplicateNew = renamable && newKey.trim() in dictValue;

        /** 一条的内容 (标题、删除按钮与各项字段). */
        const entryBody = (key: string): ReactNode => (
          <>
            <Group justify="space-between" mb="sm">
              {renamable ? (
                <DictKeyName
                  key={key}
                  name={key}
                  taken={allKeys}
                  onRename={(next) => handleRename(key, next)}
                />
              ) : (
                <Text size="sm" fw={500}>
                  {getKeyLabel(key)}
                </Text>
              )}
              {canModifyKeys && (
                <HintedActionIcon
                  label={tc("form.removeNamed", { name: key })}
                  variant="subtle"
                  color="gray"
                  size="sm"
                  onClick={() => handleRemove(key)}
                >
                  <IconTrash size={14} />
                </HintedActionIcon>
              )}
            </Group>

            {serverErrors[`${name}.${key}`] && (
              <Text size="xs" c={`${toneColor("danger")}.8`} mb="xs">
                {serverErrors[`${name}.${key}`]}
              </Text>
            )}

            {isObject(valueSchema) && valueSchema.properties ? (
              <DictEntryScope parentField={field} entryKey={key} bindEntry={false}>
                <ServerErrorsContext.Provider value={errorsOf(key)}>
                  <Stack gap={0} pl="xs">
                    {Object.entries(valueSchema.properties).map(
                      ([fieldName, fieldSchema]) =>
                        isVisibleForKey(fieldSchema, key) && (
                          // (fork) 标出设置路径, 供搜索结果跳过来
                          <Box key={fieldName} data-setting-path={`${name}.${key}.${fieldName}`}>
                            <FieldRouter
                              name={fieldName}
                              // i18n lookup uses "$" wildcard so all dict entries share one translation set
                              i18nPath={`${i18nPath}.$.${fieldName}`}
                              i18nPrefix={i18nPrefix}
                              schema={fieldSchema}
                              form={dictEntryForm}
                            />
                          </Box>
                        ),
                    )}
                  </Stack>
                </ServerErrorsContext.Provider>
                {name === SITE_CONFIG_PATH && <SiteCookiePanel site={key} />}
              </DictEntryScope>
            ) : (
              <DictEntryScope parentField={field} entryKey={key} bindEntry>
                <Stack gap={0} pl="xs" onBlur={(event) => handleEntryBlur(key, event)}>
                  <FieldRouter
                    name={`${name}:${key}`}
                    i18nPath={`${i18nPath}.$`}
                    i18nPrefix={i18nPrefix}
                    schema={valueSchema}
                    form={dictEntryForm}
                    variant={isArray(valueSchema) ? "bare" : "default"}
                  />
                </Stack>
              </DictEntryScope>
            )}
          </>
        );

        return (
          <Stack gap="xs" py="xs">
            <Group justify="space-between" align="flex-start" wrap="nowrap">
              <Stack gap={2} miw={0}>
                <Text size="sm" fw={500}>
                  {label}
                </Text>
                {description && (
                  <Text size="xs" c="dimmed">
                    {description}
                  </Text>
                )}
              </Stack>
              {canModifyKeys && (
                <Group gap={6} wrap="nowrap">
                  {keyEnum ? (
                    <Select
                      size="xs"
                      w={{ base: 110, sm: 160 }}
                      placeholder={tc("dictField.select")}
                      value={newKey || null}
                      onChange={(val) => setNewKey(val ?? "")}
                      data={keyEnum
                        .filter((k) => !(String(k) in dictValue))
                        .map((k) => ({
                          value: String(k),
                          label: getKeyLabel(String(k)),
                        }))}
                      comboboxProps={{ withinPortal: true }}
                    />
                  ) : (
                    <TextInput
                      size="xs"
                      w={{ base: 110, sm: 160 }}
                      placeholder={tc("dictField.newKey")}
                      value={newKey}
                      error={duplicateNew ? tc("dictField.duplicate") : undefined}
                      onChange={(e) => setNewKey(e.target.value)}
                      onKeyDown={(e) => {
                        // Skip Enter while IME composition is active so the key
                        // confirms the IME selection instead of adding a dict key.
                        if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                        if (e.key === "Enter") {
                          e.preventDefault();
                          handleAdd();
                        }
                      }}
                    />
                  )}
                  <HintedActionIcon
                    label={tc("form.addEntry")}
                    variant="default"
                    size="lg"
                    onClick={handleAdd}
                    disabled={!newKey.trim()}
                  >
                    <IconPlus size={14} />
                  </HintedActionIcon>
                </Group>
              )}
            </Group>

            {ownError && (
              <Text size="xs" c={`${toneColor("danger")}.8`}>
                {ownError}
              </Text>
            )}

            {entries.length === 0 ? (
              <Text size="sm" c="dimmed" ta="center" py="md">
                {tc("dictField.noEntries")}
              </Text>
            ) : tableSchema ? (
              <DictTable
                field={field}
                keys={allKeys}
                valueSchema={tableSchema}
                i18nPath={i18nPath}
                i18nPrefix={i18nPrefix}
              />
            ) : simpleMode ? (
              <Paper withBorder radius="md" style={{ overflow: "hidden" }}>
                <ScrollArea.Autosize mah={384} type="auto">
                  <Stack gap={0}>
                    {entries.map(([key], idx) => (
                      <Group
                        key={key}
                        className={classes.kvRow}
                        justify="space-between"
                        wrap="nowrap"
                        gap="sm"
                        px="sm"
                        py={6}
                        style={
                          idx === 0
                            ? undefined
                            : {
                                borderTop: "1px solid var(--mantine-color-default-border)",
                              }
                        }
                      >
                        <Text size="sm" fw={500} title={getKeyLabel(key)}>
                          {getKeyLabel(key)}
                        </Text>
                        <div
                          style={{ flex: 1, minWidth: 0 }}
                          onBlur={(event) => handleEntryBlur(key, event)}
                        >
                          <DictEntryScope parentField={field} entryKey={key} bindEntry>
                            <FieldRouter
                              name={`${name}:${key}`}
                              i18nPath={`${i18nPath}.$`}
                              i18nPrefix={i18nPrefix}
                              schema={valueSchema}
                              form={dictEntryForm}
                              variant="bare"
                            />
                          </DictEntryScope>
                        </div>
                        {canModifyKeys ? (
                          <HintedActionIcon
                            label={tc("form.removeNamed", { name: key })}
                            variant="subtle"
                            color="gray"
                            size="sm"
                            onClick={() => handleRemove(key)}
                          >
                            <IconTrash size={14} />
                          </HintedActionIcon>
                        ) : (
                          <div style={{ width: 28 }} />
                        )}
                      </Group>
                    ))}
                  </Stack>
                </ScrollArea.Autosize>
              </Paper>
            ) : (
              <Stack gap="xs">
                {keyTags && keyTagGroups && (
                  <DictKeyTagFilter
                    groups={keyTagGroups}
                    keyTags={keyTags}
                    selection={tagSelection}
                    onChange={setTagSelection}
                    tagLabel={tagLabel}
                    groupLabel={groupLabel}
                    clearLabel={tc("emptyState.clearFilters")}
                  />
                )}
                {keyTags && (tabKeys.length > 0 || keyTerm !== "") ? (
                  // (fork) 条目多: 竖排清单, 只挂载选中的那一条 (值都在上级表单里, 换条目不丢)
                  <DictKeyPicker
                    keys={tabKeys}
                    active={resolvedTab}
                    term={keyTerm}
                    onTermChange={setKeyTerm}
                    getLabel={getKeyLabel}
                    onSelect={setActiveTab}
                  >
                    {resolvedTab ? <div key={resolvedTab}>{entryBody(resolvedTab)}</div> : null}
                  </DictKeyPicker>
                ) : tabEntries.length === 0 ? (
                  <EmptyState variant="filtered" onClearFilters={() => setTagSelection({})} />
                ) : (
                  <Tabs
                    value={resolvedTab}
                    onChange={(val) => {
                      if (ignoreWheelTabChange.current) return;
                      setActiveTab(val ?? "");
                    }}
                    activateTabWithKeyboard={false}
                  >
                    <Paper withBorder radius="md" style={{ overflow: "hidden" }}>
                      <Tabs.List
                        onWheel={() => {
                          ignoreWheelTabChange.current = true;
                          const focused = document.activeElement;
                          if (
                            focused instanceof HTMLElement &&
                            focused.getAttribute("role") === "tab"
                          ) {
                            focused.blur();
                          }
                          window.clearTimeout(ignoreWheelTabTimer.current);
                          ignoreWheelTabTimer.current = window.setTimeout(() => {
                            ignoreWheelTabChange.current = false;
                          }, 120);
                        }}
                      >
                        {tabEntries.map(([key]) => (
                          <Tabs.Tab key={key} value={key}>
                            {getKeyLabel(key)}
                          </Tabs.Tab>
                        ))}
                      </Tabs.List>

                      {tabEntries.map(([key]) => (
                        <Tabs.Panel key={key} value={key} p="md">
                          {entryBody(key)}
                        </Tabs.Panel>
                      ))}
                    </Paper>
                  </Tabs>
                )}
              </Stack>
            )}
          </Stack>
        );
      }}
    </form.Field>
  );
}
