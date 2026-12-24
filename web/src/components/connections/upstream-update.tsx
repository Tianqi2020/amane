/** (fork) 官方 amane 出了新版: 合并由大模型在仓库里做, 这里给出发到项目聊天的更新请求. */
import { Button, Menu } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconCopy } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import { copyText } from "@/lib/clipboard";
import { notificationColor } from "@/lib/ui-colors";

export interface UpstreamUpdate {
  current: string;
  latest: string;
  url: string;
}

function useCopyRequest({ current, latest, url }: UpstreamUpdate) {
  const { t } = useTranslation("connections");
  const label = t("upstream.copy");
  const copy = () =>
    void copyText(t("upstream.request", { current, latest, url })).then((ok) =>
      notifications.show({
        message: t(ok ? "upstream.copied" : "upstream.copyFailed"),
        color: notificationColor(ok ? "success" : "error"),
      }),
    );
  return { label, copy };
}

export function CopyUpdateButton({ update }: { update: UpstreamUpdate }) {
  const { label, copy } = useCopyRequest(update);
  return (
    <Button size="compact-xs" variant="light" onClick={copy}>
      {label}
    </Button>
  );
}

export function CopyUpdateMenuItem({ update }: { update: UpstreamUpdate }) {
  const { label, copy } = useCopyRequest(update);
  return (
    <Menu.Item leftSection={<IconCopy size={14} />} onClick={copy}>
      {label}
    </Menu.Item>
  );
}
