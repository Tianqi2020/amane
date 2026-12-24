// (fork) 封面标记的设置: 先改本地缓存 (预览和各处封面立刻跟着变), 停手后再存.
import { useComputedColorScheme } from "@mantine/core";
import { useDebouncedCallback, useWindowEvent } from "@mantine/hooks";
import { notifications } from "@mantine/notifications";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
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
  /**
   * 这一页改出来的最新设置, 存好并重新取到之前以它为准: 查询缓存的更新要晚一拍才通知到页面 (连按方向键会丢几下),
   * 中途取回的旧设置也不会盖掉它. 另放一份在 ref 里, 同一拍里连着改几次时接着上一次的结果改.
   */
  const [draft, setDraft] = useState<MarkOverrides | null>(null);
  const latest = useRef<MarkOverrides | null>(null);
  /** 有改动还没发出去. */
  const dirty = useRef(false);
  /** 发出去还没回来的次数. */
  const inFlight = useRef(0);
  const busy = () => dirty.current || inFlight.current > 0;
  const save = useMutation({
    ...updateConfigMutation(),
    // 同一 scope 依次执行: 先发的后到也不会盖掉后改的.
    scope: { id: "cover-marks" },
    onError: (error) =>
      notifications.show({
        color: "red",
        message: extractErrorMessage(error, t("toast.operationFailed")),
      }),
    onSettled: async () => {
      inFlight.current -= 1;
      if (busy()) return;
      await queryClient.invalidateQueries({ queryKey: getConfigQueryKey() });
      if (busy()) return;
      latest.current = null;
      setDraft(null);
    },
  });

  const flush = () => {
    if (!dirty.current || latest.current === null) return;
    const marks = [...latest.current];
    dirty.current = false;
    inFlight.current += 1;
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
    const next = change(latest.current ?? cached.ui?.cover_marks ?? NO_OVERRIDES, scheme);
    if (next === null) return;
    latest.current = next;
    dirty.current = true;
    setDraft(next);
    // 正在取的旧设置回来会盖掉这次改动.
    void queryClient.cancelQueries({ queryKey });
    queryClient.setQueryData(queryKey, { ...cached, ui: { ...cached.ui, cover_marks: next } });
    flushSoon();
  };

  return {
    overrides: draft ?? config.data?.ui?.cover_marks ?? NO_OVERRIDES,
    scheme,
    ready: config.data !== undefined,
    error: config.error,
    retry: () => void config.refetch(),
    apply,
  };
}
