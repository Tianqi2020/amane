import { Button, Group } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  askReviewSuggestionsMutation,
  listBatchSuggestionsOptions,
  listBatchSuggestionsQueryKey,
} from "@/client/@tanstack/react-query.gen";
import { batchConfirmSuggestions } from "@/client/sdk.gen";
import type { ReviewSuggestionKind } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";
import { useUndoToast, withUndoBatch } from "@/lib/undo-toast";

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
  const showUndo = useUndoToast();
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
    mutationFn: (options: Parameters<typeof batchConfirmSuggestions>[0]) =>
      withUndoBatch(batchConfirmSuggestions({ ...options, throwOnError: true })),
    onSuccess: (res) => {
      const failed = Object.keys(res.failed).length;
      const skipped = res.skipped?.length ?? 0;
      showUndo(
        [
          t("reviewSuggest.done", { done: res.done.length, failed }),
          skipped > 0 ? t("reviewSuggest.skipped", { skipped }) : null,
        ]
          .filter(Boolean)
          .join(" "),
        failed > 0 || skipped > 0 ? "yellow" : "teal",
        res.undoBatch,
      );
    },
    onError,
    onSettled: () => {
      refresh();
      onChanged();
    },
  });
  const total = data?.total ?? 0;
  async function onConfirm() {
    // 点按钮时列出的这几条; 之后新出的建议、超出清单上限的都不带上.
    const listed = (data?.items ?? [])
      .filter((item) => item.applies)
      .map(({ ref_id, choice }) => ({ ref_id, choice }));
    const rest = total - listed.length;
    const ok = await confirm({
      title: t("reviewSuggest.confirmTitle"),
      message: [
        t(`reviewSuggest.confirmMessage.${kind}`, {
          total: listed.length,
          threshold: Math.round((data?.threshold ?? 0.8) * 100),
        }),
        rest > 0 ? t("reviewSuggest.confirmRest", { rest }) : null,
      ]
        .filter(Boolean)
        .join(" "),
      confirmLabel: t("reviewSuggest.confirm"),
      danger: false,
    });
    if (ok) run.mutate({ ...query, body: { items: listed } });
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
