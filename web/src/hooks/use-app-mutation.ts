import type { QueryKey } from "@tanstack/react-query";
import { type UseMutationOptions, useMutation, useQueryClient } from "@tanstack/react-query";
import { notifications } from "@mantine/notifications";
import { useTranslation } from "react-i18next";
import { extractErrorMessage } from "@/lib/api-error";
import { notificationColor, type NotificationKind } from "@/lib/ui-colors";

export interface AppMutationConfig<TData, TError, TVars> {
  mutationOptions: UseMutationOptions<TData, TError, TVars>;
  invalidates?: QueryKey[];
  successToast?: string | ((data: TData, vars: TVars) => string | null);
  /** (fork) 成功提示的类别, 缺省为已完成; 只是排进后台的传 `submitted`, 做不了的传 `warning`. */
  toastKind?: NotificationKind | ((data: TData, vars: TVars) => NotificationKind);
  onSuccess?: (data: TData, vars: TVars) => void;
  /** 自定义失败提示; 返回 null 表示不弹 (调用方自己在界面上显示). */
  errorMessage?: (error: TError) => string | null | undefined;
}

export function useAppMutation<TData, TError, TVars>(
  config: AppMutationConfig<TData, TError, TVars>,
) {
  const { t } = useTranslation("common");
  const queryClient = useQueryClient();

  return useMutation<TData, TError, TVars>({
    ...config.mutationOptions,
    onSuccess: (data, vars, onMutateResult, context) => {
      if (config.invalidates?.length) {
        for (const queryKey of config.invalidates) {
          void queryClient.invalidateQueries({ queryKey });
        }
      }
      const msg =
        typeof config.successToast === "function"
          ? config.successToast(data, vars)
          : config.successToast;
      if (msg) {
        const kind =
          typeof config.toastKind === "function" ? config.toastKind(data, vars) : config.toastKind;
        notifications.show({ color: notificationColor(kind ?? "success"), message: msg });
      }
      config.mutationOptions.onSuccess?.(data, vars, onMutateResult, context);
      config.onSuccess?.(data, vars);
    },
    onError: (error, vars, onMutateResult, context) => {
      const custom = config.errorMessage?.(error);
      if (custom !== null) {
        notifications.show({
          color: "red",
          autoClose: false, // (fork) 报错留到用户自己关
          message: custom ?? extractErrorMessage(error, t("toast.operationFailed")),
        });
      }
      config.mutationOptions.onError?.(error, vars, onMutateResult, context);
    },
  });
}
