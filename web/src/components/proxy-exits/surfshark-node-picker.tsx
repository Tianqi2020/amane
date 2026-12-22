import { MultiSelect } from "@mantine/core";
import type { AnyFieldApi } from "@tanstack/react-form";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { listSurfsharkNodesOptions } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { FieldChrome } from "../schema-form/fields/field-chrome";
import type { ArrayJSONSchema, FieldProps } from "../schema-form/schema";
import { nodeOptions } from "./surfshark-node-label";

const STALE_MS = 60 * 60_000;

/** (fork) Surfshark 节点多选. 没有选过节点时, 展开下拉才取服务器列表: 不用此功能的人打开设置页不会访问 Surfshark. */
export function SurfsharkNodePicker({
  name,
  label,
  description,
  form,
  variant,
}: FieldProps<ArrayJSONSchema>) {
  return (
    <form.Field name={name}>
      {(field: AnyFieldApi) => (
        <FieldChrome variant={variant} label={label} description={description}>
          <NodeSelect
            label={label}
            value={Array.isArray(field.state.value) ? field.state.value.map(String) : []}
            onChange={field.handleChange}
          />
        </FieldChrome>
      )}
    </form.Field>
  );
}

function NodeSelect({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string[];
  onChange: (value: string[]) => void;
}) {
  const { t, i18n } = useTranslation("settings");
  const [opened, setOpened] = useState(false);
  const list = useQuery({
    ...listSurfsharkNodesOptions(),
    enabled: opened || value.length > 0,
    staleTime: STALE_MS,
    retry: false,
  });

  return (
    <MultiSelect
      aria-label={label}
      data={nodeOptions(
        list.data?.nodes ?? [],
        value,
        i18n.language,
        t("surfshark.virtualLocation"),
      )}
      value={value}
      onChange={onChange}
      onDropdownOpen={() => setOpened(true)}
      searchable
      clearable
      placeholder={value.length === 0 ? t("surfshark.pickPlaceholder") : undefined}
      nothingFoundMessage={list.isFetching ? t("surfshark.listLoading") : t("surfshark.noMatch")}
      error={list.isError ? extractErrorMessage(list.error, t("surfshark.listFailed")) : undefined}
    />
  );
}
