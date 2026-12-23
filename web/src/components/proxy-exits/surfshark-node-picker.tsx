import { MultiSelect, type OptionsFilter, Select } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useQuery } from "@tanstack/react-query";
import { type KeyboardEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import { listSurfsharkNodesOptions } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { FieldChrome } from "../schema-form/fields/field-chrome";
import type { ArrayJSONSchema, FieldProps, TextJSONSchema } from "../schema-form/schema";
import { matchNodes, nodeOptions } from "./surfshark-node-label";

const STALE_MS = 60 * 60_000;

const filterNodes: OptionsFilter = ({ options, search }) =>
  matchNodes(
    options.filter((option) => "label" in option),
    search,
  );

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
  const [dropped, setDropped] = useState("");
  // 没有选过节点时, 展开下拉才取列表: 不用此功能的人打开设置页不会访问 Surfshark.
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
  // 高亮的选项看上去已经选中, 打完字就点别处的人会以为选好了, 而 Mantine 在离开输入框时清空打的字.
  // 所以只找到一个节点时, 离开输入框就选中它; 不能确定是哪一个时说明没有选上.
  const leave = () => {
    const found = matchNodes(options, search);
    if (search.trim() === "" || found.some((option) => saved.includes(option.value))) return;
    if (found.length === 1) onChange(multiple ? [...saved, found[0].value] : found[0].value);
    else setDropped(search.trim());
  };
  const problem = list.isError
    ? extractErrorMessage(list.error, t("surfshark.listFailed"))
    : dropped && t("surfshark.notPicked", { text: dropped });
  const shared = {
    "aria-label": label,
    data: options,
    filter: filterNodes,
    onFocus: () => setDropped(""),
    onBlur: leave,
    onKeyDown: (event: KeyboardEvent) => {
      // 打了字时回车只用来选节点, 不提交整个表单.
      if (event.key === "Enter" && search !== "") event.preventDefault();
    },
    onDropdownOpen: () => setOpened(true),
    searchable: true,
    onSearchChange: setSearch,
    // 回车选中高亮的选项. 列表比打字晚到时, 到了再高亮; 没有打字时不高亮: 选完再按一次回车不会多选一个.
    selectFirstOptionOnChange: search !== "" && list.isSuccess,
    clearable: true,
    placeholder: saved.length === 0 ? t("surfshark.pickPlaceholder") : undefined,
    nothingFoundMessage: list.isFetching ? t("surfshark.listLoading") : t("surfshark.noMatch"),
    error: problem || undefined,
  };

  return multiple ? (
    // 选过的不再列出: 再点一次会取消选中, 按过回车又去点的人会以为没有选上.
    <MultiSelect {...shared} hidePickedOptions value={saved} onChange={onChange} />
  ) : (
    <Select {...shared} value={saved[0] ?? null} onChange={(code) => onChange(code ?? "")} />
  );
}
