import type { AnyFieldApi } from "@tanstack/react-form";
import { UtcCronInput } from "@/components/forum/utc-cron-input";
import type { FieldProps, TextJSONSchema } from "../schema";
import { useFieldDomId } from "./dict-entry-form";
import { FieldChrome } from "./field-chrome";
import { fieldError } from "./field-error";

/** (fork) 按 UTC 存的定时 (x-widget: "UtcCron"), 按本机时间选. */
export function UtcCronField({
  name,
  label,
  description,
  form,
  variant,
}: FieldProps<TextJSONSchema>) {
  const id = useFieldDomId(name);
  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => {
        const raw: unknown = field.state.value;
        return (
          <FieldChrome
            variant={variant}
            label={label}
            description={description}
            error={fieldError(field)}
          >
            <UtcCronInput
              id={id}
              label=""
              value={typeof raw === "string" ? raw : ""}
              onChange={(next) => field.handleChange(next)}
            />
          </FieldChrome>
        );
      }}
    </form.Field>
  );
}
