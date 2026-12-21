import { Tooltip } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconArrowMerge } from "@tabler/icons-react";
import { useMutation } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { submitTaskMutation } from "@/client/@tanstack/react-query.gen";
import { SplitButton } from "@/components/common/split-button";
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
  const navigate = useNavigate();
  // (fork) 查重设置收进按钮右侧的下拉, 不另摆一个齿轮.
  return (
    <Tooltip label={t("dedup.actorHint")} disabled={kind !== "actor"} multiline w={280} withArrow>
      <div>
        <SplitButton
          label={t("dedup.find")}
          leftSection={<IconArrowMerge size={16} />}
          loading={submit.isPending}
          onClick={() => submit.mutate({ body: { type: "facet_dedup", kind } })}
          menuLabel={t("common:settingsLink.dedupSettings")}
          items={[
            {
              key: "settings",
              label: t("common:settingsLink.dedupSettings"),
              description: t("dedup.settingsHint"),
              onClick: () => void navigate({ to: "/settings", search: { section: "facet_dedup" } }),
            },
          ]}
        />
      </div>
    </Tooltip>
  );
}
