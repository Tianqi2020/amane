import { MultiSelect, Select } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { listSurfsharkNodesOptions } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { FieldChrome } from "../schema-form/fields/field-chrome";
import type { ArrayJSONSchema, FieldProps, TextJSONSchema } from "../schema-form/schema";
import { nodeOptions } from "./surfshark-node-label";

const STALE_MS = 60 * 60_000;

/** (fork) Surfshark 节点: 列表字段多选, 字符串字段单选 (空字符串 = 没有选). */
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
  // 没有选过节点时, 展开下拉才取列表: 不用此功能的人打开设置页不会访问 Surfshark.
  const list = useQuery({
    ...listSurfsharkNodesOptions(),
    enabled: opened || saved.length > 0,
    staleTime: STALE_MS,
    retry: false,
  });
  const shared = {
    "aria-label": label,
    data: nodeOptions(list.data?.nodes ?? [], saved, i18n.language, t("surfshark.virtualLocation")),
    onDropdownOpen: () => setOpened(true),
    searchable: true,
    onSearchChange: setSearch,
    // 没有高亮的选项时, 回车不会选中而是提交整个表单, 离开输入框后打的字又被清空, 看上去是「选了却不显示」.
    // 没有打字时不高亮: 选完再按一次回车不会多选一个.
    selectFirstOptionOnChange: search !== "",
    clearable: true,
    placeholder: saved.length === 0 ? t("surfshark.pickPlaceholder") : undefined,
    nothingFoundMessage: list.isFetching ? t("surfshark.listLoading") : t("surfshark.noMatch"),
    error: list.isError ? extractErrorMessage(list.error, t("surfshark.listFailed")) : undefined,
  };

  return multiple ? (
    <MultiSelect {...shared} value={saved} onChange={onChange} />
  ) : (
    <Select {...shared} value={saved[0] ?? null} onChange={(code) => onChange(code ?? "")} />
  );
}
