import { Indicator, Tooltip } from "@mantine/core";
import { IconBell } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { countSeriesAlertsOptions } from "@/client/@tanstack/react-query.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";

const POLL_INTERVAL_MS = 5 * 60 * 1000;

/** 顶栏铃铛: 订阅的系列有未读新片时显示数量, 点击去「系列补全 · 新片」. 没有未读时只显示安静的铃铛. */
export function SeriesAlertBell() {
  const { t } = useTranslation("seriesGaps");
  const navigate = useNavigate();
  const { data } = useQuery({
    ...countSeriesAlertsOptions(),
    refetchInterval: POLL_INTERVAL_MS,
    refetchOnWindowFocus: true,
  });
  const unread = data?.unread ?? 0;
  const label = unread > 0 ? t("alerts.bellUnread", { count: unread }) : t("alerts.bell");
  return (
    <Tooltip label={label}>
      <Indicator
        label={unread > 99 ? "99+" : unread}
        disabled={unread === 0}
        size={16}
        color="orange"
        offset={4}
      >
        <HintedActionIcon
          label={label}
          variant="subtle"
          color={unread > 0 ? "orange" : "gray"}
          size="lg"
          onClick={() => void navigate({ to: "/series-gaps", search: { tab: "new" } })}
        >
          <IconBell size={18} />
        </HintedActionIcon>
      </Indicator>
    </Tooltip>
  );
}
