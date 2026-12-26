import { Select, Text } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useTranslation } from "react-i18next";
import { toneColor } from "@/lib/ui-colors";
import { asDict, useFieldDomId } from "../schema-form/fields/dict-entry-form";
import { FieldChrome } from "../schema-form/fields/field-chrome";
import { fieldError } from "../schema-form/fields/field-error";
import type { FieldProps, TextJSONSchema } from "../schema-form/schema";

/**
 * (fork) 现在用的画质档位 (x-widget: "TranscodeProfilePicker"): 选项是表单里现有的档位名, 包括还没保存的.
 * 正在用的档位被改名或删掉时保留原名并提示, 由用户另选.
 */
export function TranscodeProfilePicker({
  name,
  label,
  description,
  form,
  variant,
}: FieldProps<TextJSONSchema>) {
  const { t } = useTranslation("settings");
  const id = useFieldDomId(name);
  const profilesName = `${name.slice(0, name.lastIndexOf("."))}.profiles`;

  return (
    <form.Field name={profilesName}>
      {(profiles: AnyFieldApi) => (
        <form.Field name={name}>
          {(field: AnyFieldApi) => {
            const value = typeof field.state.value === "string" ? field.state.value : "";
            const names = Object.keys(asDict(profiles.state.value));
            const missing = value !== "" && !names.includes(value);
            const options = missing ? [...names, value] : names;
            return (
              <FieldChrome
                variant={variant}
                htmlFor={id}
                label={label}
                description={description}
                error={fieldError(field)}
              >
                <Select
                  id={id}
                  data={options.map((option) => ({ value: option, label: option }))}
                  value={value || null}
                  allowDeselect={false}
                  onChange={(next) => {
                    if (next !== null) field.handleChange(next);
                  }}
                  comboboxProps={{ withinPortal: true }}
                />
                {missing && (
                  <Text size="xs" c={`${toneColor("warning")}.8`} mt={4}>
                    {t("transcodeProfile.missing", { name: value })}
                  </Text>
                )}
              </FieldChrome>
            );
          }}
        </form.Field>
      )}
    </form.Field>
  );
}
