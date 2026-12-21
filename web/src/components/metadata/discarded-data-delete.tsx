import { Button } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconTrash } from "@tabler/icons-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import {
  deleteAllDiscardedDataMutation,
  deleteDiscardedDataOfMutation,
  listMetadataOptions,
} from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

/** 删除后: 影片、分类计数、演员计数都变了, 整个缓存作废重取. */
function useRefreshAll() {
  const queryClient = useQueryClient();
  return () => void queryClient.invalidateQueries();
}

/** 单部弃置片: 删除这部片的项目数据 (不动 NAS 和 115 上的文件). */
export function DeleteDiscardedDataButton({
  metadataId,
  number,
  onDeleted,
}: {
  metadataId: number;
  number: string;
  onDeleted?: () => void;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const refresh = useRefreshAll();
  const mutation = useMutation({
    ...deleteDiscardedDataOfMutation(),
    onSuccess: () => {
      notifications.show({ message: t("discard.deleteData.done"), color: "teal" });
      refresh();
      onDeleted?.();
    },
    onError: (err) =>
      notifications.show({
        title: t("discard.deleteData.failed"),
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  async function handleDelete() {
    const ok = await confirm({
      title: t("discard.deleteData.title"),
      message: t("discard.deleteData.confirmOne", { number }),
      confirmLabel: t("discard.deleteData.confirm"),
    });
    if (!ok) return;
    mutation.mutate({ path: { metadata_id: metadataId } });
  }

  return (
    <Button
      size="xs"
      variant="light"
      color="red"
      leftSection={<IconTrash size={14} />}
      loading={mutation.isPending}
      onClick={() => void handleDelete()}
    >
      {t("discard.deleteData.action")}
    </Button>
  );
}

/** 弃置片视图里的「删除全部弃置片的数据」. 数量取服务端此刻的弃置片总数, 并随请求发回核对. */
export function DeleteAllDiscardedDataButton() {
  const { t } = useTranslation(["metadata", "common"]);
  const refresh = useRefreshAll();
  const { data } = useQuery(listMetadataOptions({ query: { discarded: true, limit: 1 } }));
  const count = data?.total ?? 0;
  const mutation = useMutation({
    ...deleteAllDiscardedDataMutation(),
    onSuccess: (response) => {
      notifications.show({
        message: t("discard.deleteData.doneAll", { count: response.deleted }),
        color: "teal",
      });
      refresh();
    },
    onError: (err) =>
      notifications.show({
        title: t("discard.deleteData.failed"),
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
        autoClose: false,
      }),
  });

  if (count === 0) return null;

  async function handleDelete() {
    const ok = await confirm({
      title: t("discard.deleteData.title"),
      message: t("discard.deleteData.confirmAll", { count }),
      confirmLabel: t("discard.deleteData.confirmAllLabel", { count }),
    });
    if (!ok) return;
    mutation.mutate({ body: { confirm: String(count) } });
  }

  return (
    <Button
      size="xs"
      variant="light"
      color="red"
      leftSection={<IconTrash size={14} />}
      loading={mutation.isPending}
      onClick={() => void handleDelete()}
    >
      {t("discard.deleteData.actionAll", { count })}
    </Button>
  );
}
