import { Button, Group, Input, Textarea } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useRef } from "react";
import { useTranslation } from "react-i18next";
import type { FieldProps } from "../schema";
import { isNullable, SECRET_PLACEHOLDER } from "../schema";
import type { TextJSONSchema } from "../schema/types";
import { useFieldDomId } from "./dict-entry-form";
import { FieldChrome } from "./field-chrome";
import { fieldError } from "./field-error";

/**
 * Generic text input field. Also serves as the fallback for unrecognized schema types.
 * Accepts the broad SchemaFieldProps since it may receive composed or untyped schemas.
 *
 * `x-long` renders a taller textarea (rows=8) for long-form text (notes, logs,
 * body text) that benefits from more vertical space.
 *
 * The multiline branch must use `Textarea`: a bare `Input component="textarea"`
 * inherits Input's fixed height (`--input-size` = `--input-height`), so `rows`
 * has no effect and overflowing content only shows a scrollbar.
 */
export function TextField(props: FieldProps<TextJSONSchema>) {
  return props.schema["x-secret"] === true ? (
    <SecretTextField {...props} />
  ) : (
    <PlainTextField {...props} />
  );
}

/**
 * 密钥字段 (后端 `x-secret: true`): 服务端从不回传原值, 已设置时值为 `SECRET_PLACEHOLDER`.
 * - 输入框永远不显示原值; 已设置时占位提示「已设置」, 留空 = 不改 (提交时原样带回占位, 后端保留原值).
 * - 输入新值才替换; 把刚输入的内容删空会回到「不改」.
 * - 「清除」按钮明确清除 (提交空串 / null).
 */
function SecretTextField({
  name,
  label,
  description,
  schema,
  form,
  variant,
}: FieldProps<TextJSONSchema>) {
  const id = useFieldDomId(name);
  const { t } = useTranslation("settings");
  const nullable = isNullable(schema);
  const empty = nullable ? null : "";
  // 表单里出现过占位 = 这个字段已设置; 点「清除」后才算未设置.
  const wasSet = useRef(false);

  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => {
        const value = field.state.value as string | null | undefined;
        if (value === SECRET_PLACEHOLDER) wasSet.current = true;
        const isSet = value === SECRET_PLACEHOLDER;
        const typed = isSet || !value ? "" : value;
        return (
          <FieldChrome
            variant={variant}
            htmlFor={id}
            label={label}
            description={description}
            error={fieldError(field)}
          >
            <Group gap="xs" wrap="nowrap">
              <Input
                id={id}
                type="password"
                autoComplete="new-password"
                value={typed}
                onChange={(e: React.ChangeEvent<HTMLInputElement>) =>
                  field.handleChange(
                    e.target.value || (wasSet.current ? SECRET_PLACEHOLDER : empty),
                  )
                }
                placeholder={isSet ? t("secretField.set") : t("secretField.unset")}
                style={{ flex: 1 }}
              />
              {(isSet || typed !== "") && (
                <Button
                  type="button"
                  variant="outline"
                  size="compact-sm"
                  onClick={() => {
                    wasSet.current = false;
                    field.handleChange(empty);
                  }}
                >
                  {t("secretField.clear")}
                </Button>
              )}
            </Group>
          </FieldChrome>
        );
      }}
    </form.Field>
  );
}

function PlainTextField({
  name,
  label,
  description,
  schema,
  form,
  variant,
}: FieldProps<TextJSONSchema>) {
  const id = useFieldDomId(name);
  const nullable = isNullable(schema);
  const multiline = schema["x-long"] === true;

  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => (
        <FieldChrome
          variant={variant}
          htmlFor={id}
          label={label}
          description={description}
          error={fieldError(field)}
        >
          <Group gap="xs" wrap="nowrap" align={multiline ? "flex-start" : "center"}>
            {multiline ? (
              <Textarea
                id={id}
                rows={8}
                value={(field.state.value as string) ?? ""}
                onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) =>
                  field.handleChange(e.target.value || (nullable ? null : ""))
                }
                placeholder={nullable ? "(not set)" : undefined}
                style={{ flex: 1 }}
              />
            ) : (
              <Input
                id={id}
                value={(field.state.value as string) ?? ""}
                onChange={(e: React.ChangeEvent<HTMLInputElement>) =>
                  field.handleChange(e.target.value || (nullable ? null : ""))
                }
                placeholder={nullable ? "(not set)" : undefined}
                style={{ flex: 1 }}
              />
            )}
            {nullable && field.state.value != null && (
              <Button
                type="button"
                variant="outline"
                size="compact-sm"
                onClick={() => field.handleChange(null)}
              >
                Clear
              </Button>
            )}
          </Group>
        </FieldChrome>
      )}
    </form.Field>
  );
}
