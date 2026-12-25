/** (fork) 页面核对结果里可补抓的类别: 每个站一个按钮, 确认框写明缺几处; 核对与排刮削在任务里做, 排了几部见任务结果. */
import { Button, Group } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useTranslation } from "react-i18next";
import { rescrapePagesCheckItemsMutation } from "@/client/@tanstack/react-query.gen";
import { useAppMutation } from "@/hooks/use-app-mutation";
import { confirm } from "@/lib/confirm";

/** 与后端 `sources/pages_check.py::RESCRAPABLE` 一致. */
const RESCRAPABLE = new Set([
  "hash_only_orphan",
  "lost",
  "snapshot_no_page_backfill",
  "snapshot_no_page_observed",
]);
const LIMIT = 500;

export function PagesCheckRescrape({
  category,
  sites,
}: {
  category: string;
  sites: Record<string, number>;
}) {
  const { t } = useTranslation("tasks");
  const submit = useAppMutation({
    mutationOptions: rescrapePagesCheckItemsMutation(),
    onSuccess: () =>
      notifications.show({
        color: "blue",
        message: t("result.sourcesPagesCheck.rescrape.submitted"),
      }),
  });
  if (!RESCRAPABLE.has(category)) return null;

  const start = async (site: string, missing: number) => {
    const message = t("result.sourcesPagesCheck.rescrape.message", { site, num: missing });
    const ok = await confirm({
      title: t("result.sourcesPagesCheck.rescrape.title"),
      message:
        missing > LIMIT
          ? `${message} ${t("result.sourcesPagesCheck.rescrape.capped", { limit: LIMIT })}`
          : message,
      confirmLabel: t("result.sourcesPagesCheck.rescrape.confirm"),
      danger: false,
    });
    if (ok) submit.mutate({ body: { category, site, limit: LIMIT } });
  };

  return (
    <Group gap="xs">
      {Object.entries(sites)
        .filter(([, count]) => count > 0)
        .map(([site, count]) => (
          <Button
            key={site}
            size="xs"
            variant="default"
            loading={submit.isPending}
            onClick={() => void start(site, count)}
          >
            {t("result.sourcesPagesCheck.rescrape.button", { site })}
          </Button>
        ))}
    </Group>
  );
}
