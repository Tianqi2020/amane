import { Button, Menu, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLanguage } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { submitTaskMutation } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";

/**
 * 「补译简介」: 提交 `actor_overview_translate` 任务 (只翻译、不重新抓取).
 * 默认只处理没翻译过或上次失败的演员; 「全部重新翻译」忽略记录状态并跳过译文缓存.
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
        <Menu.Item
          onClick={() => submit.mutate({ body: { type: "actor_overview_translate", force: true } })}
        >
          <Text size="sm">{t("browse.overviewTranslation.batchAll")}</Text>
          <Text size="xs" c="dimmed">
            {t("browse.overviewTranslation.batchAllDesc")}
          </Text>
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}
