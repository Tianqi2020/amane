import { Button, Tooltip } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconArrowMerge } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { submitTaskMutation } from "@/client/@tanstack/react-query.gen";
import { SettingsLink } from "@/components/common/settings-link";
import type { FacetDedupKind } from "@/client/types.gen";
import { extractErrorMessage } from "@/lib/api-error";

function SubmittedMessage() {
  const { t } = useTranslation("metadata");
  return (
    <>
      {t("dedup.submitted")}{" "}
      <Link to="/nfo-reviews" search={{ tab: "facetDedup" }}>
        {t("dedup.openReviews")}
      </Link>
    </>
  );
}

/** 「查找重复」: 提交该分类的重名查重任务, 成功后给出去审核页的链接. */
export function FacetDedupButton({ kind }: { kind: FacetDedupKind }) {
  const { t } = useTranslation(["metadata", "common"]);
  const submit = useMutation({
    ...submitTaskMutation(),
    onSuccess: () =>
      notifications.show({
        color: "blue",
        message: <SubmittedMessage />,
      }),
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });
  return (
    <>
      <Tooltip label={t("dedup.actorHint")} disabled={kind !== "actor"} multiline w={280} withArrow>
        <Button
          variant="default"
          leftSection={<IconArrowMerge size={16} />}
          loading={submit.isPending}
          onClick={() => submit.mutate({ body: { type: "facet_dedup", kind } })}
        >
          {t("dedup.find")}
        </Button>
      </Tooltip>
      {/* (fork) 自动合并、同步 NFO 等选项在设置的「重名查重」页 */}
      <SettingsLink section="facet_dedup" label={t("common:settingsLink.dedupSettings")} />
    </>
  );
}
