import { Badge, Tooltip } from "@mantine/core";
import { IconExternalLink } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";

/** 资料来源的站名标签; 有页面网址时点开该站页面 (新标签页), 没有时只显示站名. */
export function SourcePageBadge({
  site,
  url,
  color,
}: {
  site: string;
  url: string | null | undefined;
  color: string;
}) {
  const { t } = useTranslation("metadata");
  if (url == null) {
    return (
      <Badge color={color} variant="light">
        {site}
      </Badge>
    );
  }
  return (
    <Tooltip label={t("actors.identity.openPage")}>
      <Badge
        component="a"
        href={url}
        target="_blank"
        rel="noreferrer"
        color={color}
        variant="light"
        rightSection={<IconExternalLink size={12} />}
        style={{ cursor: "pointer", textDecoration: "none" }}
      >
        {site}
      </Badge>
    </Tooltip>
  );
}
