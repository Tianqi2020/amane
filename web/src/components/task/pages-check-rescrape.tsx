/** (fork) 页面核对结果里可补抓的类别: 每个站一个按钮, 确认框写明会补抓几部. */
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
  const preview = useAppMutation({ mutationOptions: rescrapePagesCheckItemsMutation() });
  const submit = useAppMutation({
    mutationOptions: rescrapePagesCheckItemsMutation(),
    successToast: (data) =>
      t("result.sourcesPagesCheck.rescrape.submitted", { count: data.submitted }),
  });
  if (!RESCRAPABLE.has(category)) return null;

  const start = async (site: string) => {
    const body = { category, site, limit: LIMIT };
    const found = await preview.mutateAsync({ body: { ...body, dry_run: true } }).catch(() => null);
    if (found === null) return;
    if (found.submitted === 0) {
      notifications.show({ message: t("result.sourcesPagesCheck.rescrape.nothing") });
      return;
    }
    const message = t("result.sourcesPagesCheck.rescrape.message", {
      site,
      count: found.submitted,
    });
    const ok = await confirm({
      title: t("result.sourcesPagesCheck.rescrape.title"),
      message:
        found.submitted >= LIMIT
          ? `${message} ${t("result.sourcesPagesCheck.rescrape.capped", { limit: LIMIT })}`
          : message,
      confirmLabel: t("result.sourcesPagesCheck.rescrape.confirm"),
    });
    if (ok) submit.mutate({ body });
  };

  return (
    <Group gap="xs">
      {Object.entries(sites)
        .filter(([, count]) => count > 0)
        .map(([site]) => (
          <Button
            key={site}
            size="xs"
            variant="default"
            loading={preview.isPending || submit.isPending}
            onClick={() => void start(site)}
          >
            {t("result.sourcesPagesCheck.rescrape.button", { site })}
          </Button>
        ))}
    </Group>
  );
}
