import { Button, Menu, Text } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconLanguage } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { listActors } from "@/client/sdk.gen";
import { submitTaskMutation } from "@/client/@tanstack/react-query.gen";
import { extractErrorMessage } from "@/lib/api-error";
import { confirm } from "@/lib/confirm";

const STATUSES = ["ok", "failed", "skipped", "pending"] as const;

/** 有简介的演员数 (四种翻译状态之和; 没有简介和简介被锁定且无记录的不在内). */
async function countWithOverview(): Promise<number> {
  const totals = await Promise.all(
    STATUSES.map(async (overview_translation) => {
      const res = await listActors({
        query: { overview_translation, limit: 1 },
        throwOnError: true,
      });
      return res.data.total;
    }),
  );
  return totals.reduce((a, b) => a + b, 0);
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
        body: { type: "actor_overview_translate", force: true, confirm_all: true },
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
