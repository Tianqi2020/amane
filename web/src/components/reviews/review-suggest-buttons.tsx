import { Button, Group } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  askReviewSuggestionsMutation,
  batchConfirmSuggestionsMutation,
  listBatchSuggestionsOptions,
  listBatchSuggestionsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import type { ReviewSuggestionKind } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

/**
 * 大模型先判 + 建议批量确认 (共演待审、演员资料来源待审): 「让大模型先判」给还没有建议的待审行出建议,
 * 「建议批量确认」把把握度达到门槛的整批一键执行 (共演: 采纳 / 撤回; 演员来源: 保留库里现值). 每条依据都留着, 可撤回.
 */
export function ReviewSuggestButtons({
  kind,
  size = "sm",
  part,
  onChanged,
}: {
  kind: ReviewSuggestionKind;
  size?: "xs" | "sm";
  /** 只要其中一个按钮时给 (落盘前确认把「先判」收进「更多」); 缺省两个都显示. */
  part?: "ask" | "confirm";
  /** 批量确认后待审列表要重取. */
  onChanged: () => void;
}) {
  const { t } = useTranslation(["nfoReviews", "common"]);
  const queryClient = useQueryClient();
  const query = { path: { kind } };
  const { data } = useQuery(listBatchSuggestionsOptions(query));
  const refresh = () =>
    void queryClient.invalidateQueries({ queryKey: listBatchSuggestionsQueryKey(query) });
  const onError = (err: unknown) =>
    notifications.show({
      message: extractErrorMessage(err, t("common:toast.operationFailed")),
      color: "red",
    });
  const ask = useMutation({
    ...askReviewSuggestionsMutation(),
    onSuccess: (res) => {
      notifications.show({
        message: res.unavailable
          ? t("reviewSuggest.unavailable")
          : t("reviewSuggest.asked", {
              asked: res.asked,
              suggested: res.suggested,
              failed: res.failed,
            }),
        color: res.unavailable || res.failed > 0 ? "yellow" : "teal",
      });
      refresh();
    },
    onError,
  });
  const run = useMutation({
    ...batchConfirmSuggestionsMutation(),
    onSuccess: (res) => {
      const failed = Object.keys(res.failed).length;
      notifications.show({
        message: t("reviewSuggest.done", { done: res.done.length, failed }),
        color: failed > 0 ? "yellow" : "teal",
      });
    },
    onError,
    onSettled: () => {
      refresh();
      onChanged();
    },
  });
  const total = data?.total ?? 0;
  async function onConfirm() {
    const ok = await confirm({
      title: t("reviewSuggest.confirmTitle"),
      message: t(`reviewSuggest.confirmMessage.${kind}`, {
        total,
        threshold: Math.round((data?.threshold ?? 0.8) * 100),
      }),
      confirmLabel: t("reviewSuggest.confirm"),
      danger: false,
    });
    if (ok) run.mutate({ ...query, body: {} });
  }
  const showAsk = part !== "confirm";
  const showConfirm = part !== "ask" && total > 0;
  if (!showAsk && !showConfirm) return null;
  return (
    <Group gap="xs">
      {showAsk && (
        <Button
          size={size}
          variant="default"
          loading={ask.isPending}
          onClick={() => ask.mutate(query)}
        >
          {t("reviewSuggest.ask")}
        </Button>
      )}
      {showConfirm && (
        <Button
          size={size}
          variant="light"
          loading={run.isPending}
          onClick={() => void onConfirm()}
        >
          {t("reviewSuggest.button", { total })}
        </Button>
      )}
    </Group>
  );
}
