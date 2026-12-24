// (fork) 封面标记的设置: 先改本地缓存 (预览和各处封面立刻跟着变), 停手后再存.
import { useComputedColorScheme } from "@mantine/core";
import { useDebouncedCallback, useWindowEvent } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";
import { useTranslation } from "react-i18next";
import {
  getConfigOptions,
  getConfigQueryKey,
  updateConfigMutation,
} from "@/client/@tanstack/react-query.gen";
import type { CoverMarkStyle } from "@/client/types.gen";
import { useConfig } from "@/hooks/use-config";
import { extractErrorMessage } from "@/lib/api-error";
import type { ColorScheme, MarkOverrides } from "@/lib/cover-marks/resolve";
import { NO_OVERRIDES } from "@/lib/cover-marks/resolve";

const SAVE_DELAY_MS = 400;

export function useCoverMarkSettings() {
  const { t } = useTranslation("common");
  const queryClient = useQueryClient();
  const scheme = useComputedColorScheme("dark");
  const config = useConfig();
  /** 改了还没存的; 存着的时候又改, 就留给下一次. */
  const unsaved = useRef<MarkOverrides | null>(null);
  const save = useMutation({
    ...updateConfigMutation(),
    // 同一 scope 依次执行: 先发的后到也不会盖掉后改的.
    scope: { id: "cover-marks" },
    onError: (error) =>
      notifications.show({
        color: "red",
        message: extractErrorMessage(error, t("toast.operationFailed")),
      }),
    onSettled: () => {
      if (unsaved.current === null) {
        void queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
      }
    },
  });

  const flush = () => {
    if (unsaved.current === null) return;
    const marks = [...unsaved.current];
    unsaved.current = null;
    // keepalive: 刚改完就关页面或刷新时请求仍送达.
    save.mutate({ body: { ui: { cover_marks: marks } }, keepalive: true });
  };
  const flushSoon = useDebouncedCallback(flush, { delay: SAVE_DELAY_MS, flushOnUnmount: true });
  useWindowEvent("pagehide", flush);

  /** `change` 收到最新的设置, 返回新的设置; 返回 null 表示不用改. */
  const apply = (
    change: (overrides: MarkOverrides, scheme: ColorScheme) => CoverMarkStyle[] | null,
  ) => {
    const { queryKey } = getConfigOptions();
    const cached = queryClient.getQueryData(queryKey);
    if (cached === undefined) return;
    const next = change(unsaved.current ?? cached.ui?.cover_marks ?? NO_OVERRIDES, scheme);
    if (next === null) return;
    unsaved.current = next;
    // 正在取的旧设置回来会盖掉这次改动.
    void queryClient.cancelQueries({ queryKey });
    queryClient.setQueryData(queryKey, { ...cached, ui: { ...cached.ui, cover_marks: next } });
    flushSoon();
  };

  return {
    overrides: config.data?.ui?.cover_marks ?? NO_OVERRIDES,
    scheme,
    ready: config.data !== undefined,
    error: config.error,
    retry: () => void config.refetch(),
    apply,
  };
}

export type ApplyMarkChange = ReturnType<typeof useCoverMarkSettings>["apply"];
