import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  getConfigOptions,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import { getConfigSchema } from "@/client/sdk.gen";
import type { JSONSchemaObject } from "@/components/schema-form/schema";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { extractClearConfirm, extractFieldErrors } from "@/lib/api-error";

/** @param enabled (fork) 顶栏搜索打开后才取. */
export function useConfigSchema({ enabled = true }: { enabled?: boolean } = {}) {
  return useQuery({
    enabled,
    queryKey: ["config-schema"],
    queryFn: async () => {
      const { data } = await getConfigSchema();
      // OpenAPI schema 运行时对象 → Schema 表单内部类型.
      return data as JSONSchemaObject;
    },
  });
}

export function useConfig() {
  return useQuery(getConfigOptions());
}

/** @param handlesClearConfirm (fork) 调用方自己弹窗处理「要清空已保存的凭据 / 出口」的 409 (设置页), 不再弹失败提示. */
export function useUpdateConfig({
  handlesClearConfirm = false,
}: { handlesClearConfirm?: boolean } = {}) {
  const { t } = useTranslation("common");
  return useAppMutation({
    mutationOptions: updateConfigMutation(),
    invalidates: [getConfigQueryKey()],
    successToast: t("toast.configSaved"),
    // 逐字段错误显示在对应字段下; 弹窗只放第一条中文说明和条数, 不放整段原文.
    errorMessage: (error) => {
      if (handlesClearConfirm && extractClearConfirm(error).length > 0) return null;
      const fields = extractFieldErrors(error);
      if (fields.length === 0) return undefined;
      return fields.length === 1
        ? fields[0].message
        : t("toast.configInvalid", { first: fields[0].message, count: fields.length });
    },
  });
}
