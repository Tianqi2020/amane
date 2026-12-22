import { Autocomplete, Group, Text } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useTranslation } from "react-i18next";
import {
  LATEST_CLAUDE_MODELS,
  latestClaudeLine,
  latestResolver,
  type LatestResolver,
} from "@/lib/claude-models";
import type { FieldProps, TextJSONSchema } from "../schema";
import { useFieldDomId } from "./dict-entry-form";
import { FieldChrome } from "./field-chrome";
import { fieldError } from "./field-error";

/**
 * (fork) 模型名 (x-widget: "ModelPicker"): 照旧可以填任意名字, 用 Claude 时另可从下拉里选「最新 Opus」等,
 * 之后出新型号不用再改设置. 同一段设置的 `api_type` / `provider` 决定有没有这些选项.
 */
export function ModelField({
  name,
  label,
  description,
  form,
  variant,
}: FieldProps<TextJSONSchema>) {
  const { t } = useTranslation("settings");
  const id = useFieldDomId(name);
  const section = name.slice(0, name.lastIndexOf("."));

  const noteFor = (value: string, resolver: LatestResolver) => {
    const line = latestClaudeLine(value);
    if (line === undefined) return null;
    if (resolver === null) return { color: "yellow", text: t("modelField.unsupported") };
    const text =
      resolver === "claude_code"
        ? t("modelField.byClaudeCode", { line })
        : t("modelField.byApi", { line });
    return { color: "dimmed", text };
  };

  const render = (field: AnyFieldApi, resolver: LatestResolver) => {
    const raw: unknown = field.state.value;
    const value = typeof raw === "string" ? raw : "";
    const note = noteFor(value, resolver);
    return (
      <FieldChrome
        variant={variant}
        htmlFor={id}
        label={label}
        description={description}
        error={fieldError(field)}
      >
        <Autocomplete
          id={id}
          value={value}
          onChange={(next) => field.handleChange(next)}
          data={resolver === null ? [] : LATEST_CLAUDE_MODELS.map((m) => m.value)}
          // 默认按输入框里的字过滤, 已填着具体型号时就一个选项都不剩.
          filter={({ options }) => options}
          renderOption={({ option }) => (
            <Group gap="xs" wrap="nowrap">
              <Text size="sm">
                {t("modelField.latest", { line: latestClaudeLine(option.value) })}
              </Text>
              <Text size="xs" c="dimmed">
                {option.value}
              </Text>
            </Group>
          )}
          comboboxProps={{ withinPortal: true }}
        />
        {note && (
          <Text size="xs" c={note.color} mt={4}>
            {note.text}
          </Text>
        )}
      </FieldChrome>
    );
  };

  // 翻译与智能体没有 provider 这一项, 读到的是 undefined.
  return (
    <form.Field name={`${section}.provider`}>
      {(provider: AnyFieldApi) => (
        <form.Field name={`${section}.api_type`}>
          {(apiType: AnyFieldApi) => (
            <form.Field name={name}>
              {(field: AnyFieldApi) =>
                render(field, latestResolver(provider.state.value, apiType.state.value))
              }
            </form.Field>
          )}
        </form.Field>
      )}
    </form.Field>
  );
}
