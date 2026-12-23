import { Button, Checkbox, Group, Paper, Pill, Radio, Stack, Text, TextInput } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { listSurfsharkNodesOptions } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { FieldChrome } from "../schema-form/fields/field-chrome";
import type { ArrayJSONSchema, FieldProps, TextJSONSchema } from "../schema-form/schema";
import { matchNodes, nodeOptions } from "./surfshark-node-label";

const STALE_MS = 60 * 60_000;

/**
 * (fork) Surfshark 节点: 列表字段多选, 字符串字段单选 (空字符串 = 没有选).
 *
 * 列表直接展开在页面里, 不用 Mantine 的下拉: 下拉在输入框失去焦点时关闭, 有的浏览器环境里按下鼠标就先失去焦点,
 * 点击落空, 打的字也被清空.
 */
export function SurfsharkNodePicker({
  name,
  schema,
  label,
  description,
  form,
  variant,
}: FieldProps<ArrayJSONSchema | TextJSONSchema>) {
  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => {
        const value: unknown = field.state.value;
        const saved = Array.isArray(value) ? value.map(String) : value ? [String(value)] : [];
        return (
          <FieldChrome variant={variant} label={label} description={description}>
            <NodeSelect
              label={label}
              multiple={schema.type === "array"}
              saved={saved}
              onChange={field.handleChange}
            />
          </FieldChrome>
        );
      }}
    </form.Field>
  );
}

function NodeSelect({
  label,
  multiple,
  saved,
  onChange,
}: {
  label: string;
  multiple: boolean;
  saved: string[];
  onChange: (value: string[] | string) => void;
}) {
  const { t, i18n } = useTranslation("settings");
  const [opened, setOpened] = useState(false);
  const [search, setSearch] = useState("");
  // 没有选过节点时, 展开后才取列表: 不用此功能的人打开设置页不会访问 Surfshark.
  const list = useQuery({
    ...listSurfsharkNodesOptions(),
    enabled: opened || saved.length > 0,
    staleTime: STALE_MS,
    retry: false,
  });
  const options = nodeOptions(
    list.data?.nodes ?? [],
    saved,
    i18n.language,
    t("surfshark.virtualLocation"),
  );
  const found = matchNodes(options, search);
  const names = new Map(options.map((option) => [option.value, option.label]));

  const pick = (code: string, on: boolean) => {
    const others = saved.filter((item) => item !== code);
    if (multiple) onChange(on ? [...others, code] : others);
    else onChange(on ? code : "");
  };
  const Mark = multiple ? Checkbox : Radio;

  return (
    <Stack gap="xs" role="group" aria-label={label}>
      <Group gap="xs">
        {saved.map((code) => (
          <Pill
            key={code}
            bd="1px solid default-border"
            withRemoveButton
            onRemove={() => pick(code, false)}
          >
            {names.get(code)}
          </Pill>
        ))}
        {saved.length === 0 && (
          <Text size="sm" c="dimmed">
            {t("surfshark.nonePicked")}
          </Text>
        )}
        <Button size="xs" variant="default" onClick={() => setOpened(!opened)}>
          {opened ? t("surfshark.closeList") : t("surfshark.openList")}
        </Button>
      </Group>
      {list.isError && (
        <Text size="xs" c="red">
          {extractErrorMessage(list.error, t("surfshark.listFailed"))}
        </Text>
      )}
      {opened && (
        <Paper withBorder p="sm">
          <TextInput
            aria-label={t("surfshark.pickPlaceholder")}
            placeholder={t("surfshark.pickPlaceholder")}
            value={search}
            onChange={(event) => setSearch(event.currentTarget.value)}
            onKeyDown={(event) => {
              if (event.key !== "Enter") return;
              event.preventDefault(); // 不提交整个表单
              if (found.length === 1) pick(found[0].value, true);
            }}
          />
          <Stack gap={0} mt="xs" mah={260} style={{ overflowY: "auto" }}>
            {found.map((option) => (
              <Mark
                key={option.value}
                py={6}
                label={option.label}
                checked={saved.includes(option.value)}
                onChange={(event) => pick(option.value, event.currentTarget.checked)}
              />
            ))}
            {found.length === 0 && !list.isError && (
              <Text size="sm" c="dimmed">
                {list.isFetching ? t("surfshark.listLoading") : t("surfshark.noMatch")}
              </Text>
            )}
          </Stack>
        </Paper>
      )}
    </Stack>
  );
}
