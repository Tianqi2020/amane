import { Button, Menu, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLanguage } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { overviewTranslateCount } from "@/client/sdk.gen";
import { submitTaskMutation } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

/** 「全部重新翻译」会处理的演员数 (服务端口径: 有简介、不含手写的). */
async function countWithOverview(): Promise<number> {
  const res = await overviewTranslateCount({ throwOnError: true });
  return res.data.count;
}

/**
 * 「补译简介」: 提交 `actor_overview_translate` 任务 (只翻译、不重新抓取).
 * 默认只处理没翻译过或上次失败的演员; 「全部重新翻译」先确认 (写明数量), 忽略记录状态并跳过译文缓存.
 */
export function ActorOverviewTranslateButton() {
  const { t } = useTranslation(["metadata", "common"]);
  const submit = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({ color: "blue", message: t("browse.overviewTranslation.queued") }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  const retranslateAll = async () => {
    let count: number;
    try {
      count = await countWithOverview();
    } catch (err) {
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      });
      return;
    }
    const ok = await confirm({
      title: t("browse.overviewTranslation.confirmAllTitle"),
      message: t("browse.overviewTranslation.confirmAllMessage", { count }),
      confirmLabel: t("browse.overviewTranslation.batchAll"),
      danger: false,
    });
    if (ok) {
      submit.mutate({
        // (fork) 只重做简介: 已经译好的一句话介绍不动
        body: {
          type: "actor_overview_translate",
          force: true,
          confirm_all: true,
          keep_taglines: true,
        },
      });
    }
  };
  return (
    <Menu shadow="md" position="bottom-end">
      <Menu.Target>
        <Button
          variant="default"
          leftSection={<IconLanguage size={16} />}
          loading={submit.isPending}
        >
          {t("browse.overviewTranslation.batch")}
        </Button>
      </Menu.Target>
      <Menu.Dropdown>
        <Menu.Item
          onClick={() =>
            submit.mutate({ body: { type: "actor_overview_translate", force: false } })
          }
        >
          <Text size="sm">{t("browse.overviewTranslation.batchPending")}</Text>
          <Text size="xs" c="dimmed">
            {t("browse.overviewTranslation.batchPendingDesc")}
          </Text>
        </Menu.Item>
        <Menu.Item onClick={() => void retranslateAll()}>
          <Text size="sm">{t("browse.overviewTranslation.batchAll")}</Text>
          <Text size="xs" c="dimmed">
            {t("browse.overviewTranslation.batchAllDesc")}
          </Text>
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}
