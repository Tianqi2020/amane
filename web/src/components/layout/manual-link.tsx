// (fork) 顶栏「?」: 用户手册的入口 (窄屏在侧栏底部). 设置里隐藏「用户手册」时不显示.
import { IconHelp } from "@tabler/icons-react";
import { useLocation, useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { useFeatureVisible } from "@/lib/feature-visibility";

interface ManualLinkProps {
  visibleFrom?: "sm";
  onNavigate?: () => void;
}

export function ManualLink({ visibleFrom, onNavigate }: ManualLinkProps) {
  const { t } = useTranslation("common");
  const navigate = useNavigate();
  const { pathname } = useLocation();
  if (!useFeatureVisible("manual")) return null;
  return (
    <HintedActionIcon
      variant="subtle"
      color={pathname === "/manual" ? "brand" : "gray"}
      size="lg"
      visibleFrom={visibleFrom}
      onClick={() => {
        onNavigate?.();
        void navigate({ to: "/manual" });
      }}
      label={t("nav.manual")}
    >
      <IconHelp size={18} />
    </HintedActionIcon>
  );
}
