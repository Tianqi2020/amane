import { Paper, ScrollArea, Table, Text } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useTranslation } from "react-i18next";
import { useDictKeyI18n, useSchemaI18n } from "../hooks";
import type { JSONSchemaObject, ObjectJSONSchema } from "../schema";
import { isObject, isSimpleScalar } from "../schema";
import { DictEntryScope, dictEntryForm } from "./dict-entry-form";
import { FieldRouter } from "./field-router";

/**
 * 表格形态的前提: 键集合固定 (`x-frozen-keys`), 值是对象, 且每个属性都是单行标量控件.
 * 满足时 DictField 把每个 key 渲染成一行、每个属性一列, 取代逐 key 的标签页.
 */
export function isTableDictValue(valueSchema: JSONSchemaObject): valueSchema is ObjectJSONSchema {
  if (!isObject(valueSchema) || valueSchema.properties == null) return false;
  const props = Object.values(valueSchema.properties);
  return props.length > 0 && props.every(isSimpleScalar);
}

function ColumnHeader({
  path,
  schema,
  prefix,
}: {
  path: string;
  schema: JSONSchemaObject;
  prefix: string;
}) {
  const { label } = useSchemaI18n(path, schema, prefix);
  return <Table.Th>{label}</Table.Th>;
}

/** 行说明: 译文里有 `${i18nPath}.hints.${key}` 才显示 (如中文字幕一行没有 {value}). */
function useRowHint(i18nPath: string, prefix: string) {
  const { t, i18n } = useTranslation(prefix.split(":")[0] as never);
  const keyPath = prefix.includes(":") ? prefix.slice(prefix.indexOf(":") + 1) : "";
  return (key: string): string | null => {
    const full = keyPath ? `${keyPath}.${i18nPath}.hints.${key}` : `${i18nPath}.hints.${key}`;
    return i18n.exists(full) ? String(t(full as never)) : null;
  };
}

interface DictTableProps {
  field: AnyFieldApi;
  keys: readonly string[];
  valueSchema: ObjectJSONSchema;
  i18nPath: string;
  i18nPrefix: string;
}

export function DictTable({ field, keys, valueSchema, i18nPath, i18nPrefix }: DictTableProps) {
  const getKeyLabel = useDictKeyI18n(i18nPath, i18nPrefix);
  const getHint = useRowHint(i18nPath, i18nPrefix);
  const props = Object.entries(valueSchema.properties ?? {});
  const entryPath = `${i18nPath}.$`;

  return (
    <Paper withBorder radius="md" style={{ overflow: "hidden" }}>
      <ScrollArea type="auto">
        <Table verticalSpacing="xs" miw={560}>
          <Table.Thead>
            <Table.Tr>
              <ColumnHeader path={entryPath} schema={valueSchema} prefix={i18nPrefix} />
              {props.map(([prop, propSchema]) => (
                <ColumnHeader
                  key={prop}
                  path={`${entryPath}.${prop}`}
                  schema={propSchema}
                  prefix={i18nPrefix}
                />
              ))}
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {keys.map((key) => {
              const hint = getHint(key);
              return (
                <Table.Tr key={key}>
                  <Table.Td style={{ verticalAlign: "top" }}>
                    <Text size="sm" fw={500} style={{ whiteSpace: "nowrap" }}>
                      {getKeyLabel(key)}
                    </Text>
                    {hint && (
                      <Text size="xs" c="dimmed">
                        {hint}
                      </Text>
                    )}
                  </Table.Td>
                  {props.map(([prop, propSchema]) => (
                    <Table.Td key={prop}>
                      <DictEntryScope parentField={field} entryKey={key} bindEntry={false}>
                        <FieldRouter
                          name={prop}
                          i18nPath={`${entryPath}.${prop}`}
                          i18nPrefix={i18nPrefix}
                          schema={propSchema}
                          form={dictEntryForm}
                          variant="bare"
                        />
                      </DictEntryScope>
                    </Table.Td>
                  ))}
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </ScrollArea>
    </Paper>
  );
}
