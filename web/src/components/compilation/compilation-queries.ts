import { notifications } from "@mantine/notifications";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  compilationStatusQueryKey,
  editMovieCompilationMutation,
  getMetadataQueryKey,
  getMovieCompilationHeadlineQueryKey,
  getMovieCompilationQueryKey,
  listMetadataQueryKey,
  recheckMovieSoundMutation,
} from "@/client/@tanstack/react-query.gen";
import type { LinkDecision } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";

/** 改一条收录关系; 对方与同一部合集里的其它片也受影响, 因此影片详情按接口名整组失效. */
export function useLinkEdit(metadataId: number, onDone?: () => void) {
  const { t } = useTranslation("common");
  const queryClient = useQueryClient();
  const mutation = useMutation({
    ...editMovieCompilationMutation(),
    onSuccess: (detail) => {
      queryClient.setQueryData(
        getMovieCompilationQueryKey({ path: { metadata_id: metadataId } }),
        detail,
      );
      const [film] = getMetadataQueryKey({ path: { metadata_id: metadataId } });
      const [links] = getMovieCompilationQueryKey({ path: { metadata_id: metadataId } });
      const [headline] = getMovieCompilationHeadlineQueryKey({
        path: { metadata_id: metadataId },
      });
      for (const queryKey of [
        [{ _id: film._id }],
        [{ _id: headline._id }],
        [{ _id: links._id }],
        listMetadataQueryKey(),
        compilationStatusQueryKey(),
      ]) {
        void queryClient.invalidateQueries({ queryKey });
      }
      onDone?.();
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("toast.operationFailed")),
        color: "red",
      }),
  });
  return {
    pending: mutation.isPending,
    edit: (source: string, decision: LinkDecision) =>
      mutation.mutate({ path: { metadata_id: metadataId }, body: { source, decision } }),
  };
}

/** 用声纹重新核对这部合集; 在后台做, 详情页每隔一会儿自己刷新到做完为止. */
export function useSoundRecheck(metadataId: number) {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const mutation = useMutation({
    ...recheckMovieSoundMutation(),
    onSuccess: () => {
      notifications.show({ color: "blue", message: t("compilation.sound.submitted") });
      const path = { metadata_id: metadataId };
      return Promise.all(
        [getMovieCompilationQueryKey({ path }), getMovieCompilationHeadlineQueryKey({ path })].map(
          (queryKey) => queryClient.invalidateQueries({ queryKey }),
        ),
      );
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  return {
    pending: mutation.isPending,
    recheck: () => mutation.mutate({ path: { metadata_id: metadataId } }),
  };
}
