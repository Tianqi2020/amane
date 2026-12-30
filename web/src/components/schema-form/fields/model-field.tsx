import type { AnyFieldApi } from "@tanstack/react-form";
import { latestResolver, type LatestResolver } from "@/lib/claude-models";
import type { FieldProps, TextJSONSchema } from "../schema";
import { useFieldDomId } from "./dict-entry-form";
import { FieldChrome } from "./field-chrome";
import { fieldError } from "./field-error";
import { ModelInput } from "./model-input";

/**
 * (fork) 模型名 (x-widget: "ModelPicker"): 照旧可以填任意名字, 用 Claude 时另可从下拉里选「最新 Opus」等,
 * 之后出新型号不用再改设置. 同一段设置的 `api_type` / `provider` 决定有没有这些选项.
 * 带 `x-fallback-of` 的是备用型号, 该扩展指向同一段里的主用型号字段.
 */
export function ModelField({
  name,
  schema,
  label,
  description,
  form,
  variant,
}: FieldProps<TextJSONSchema>) {
  const id = useFieldDomId(name);
  const section = name.slice(0, name.lastIndexOf("."));
  const fallbackOf = schema["x-fallback-of"];

  const render = (field: AnyFieldApi, resolver: LatestResolver, primary?: string) => {
    const raw: unknown = field.state.value;
    return (
      <FieldChrome
        variant={variant}
        htmlFor={id}
        label={label}
        description={description}
        error={fieldError(field)}
      >
        <ModelInput
          id={id}
          value={typeof raw === "string" ? raw : ""}
          onChange={(next) => field.handleChange(next)}
          resolver={resolver}
          fallbackOf={primary}
        />
      </FieldChrome>
    );
  };

  const body = (resolver: LatestResolver) => {
    const own = (primary?: string) => (
      <form.Field name={name}>
        {(field: AnyFieldApi) => render(field, resolver, primary)}
      </form.Field>
    );
    if (fallbackOf === undefined) return own();
    return (
      <form.Field name={`${section}.${fallbackOf}`}>
        {(primary: AnyFieldApi) => {
          const value: unknown = primary.state.value;
          return own(typeof value === "string" ? value : "");
        }}
      </form.Field>
    );
  };

  // 翻译与智能体没有 provider 这一项, 读到的是 undefined.
  return (
    <form.Field name={`${section}.provider`}>
      {(provider: AnyFieldApi) => (
        <form.Field name={`${section}.api_type`}>
          {(apiType: AnyFieldApi) =>
            body(latestResolver(provider.state.value, apiType.state.value))
          }
        </form.Field>
      )}
    </form.Field>
  );
}
