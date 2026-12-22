import { Button } from "@mantine/core";
import { IconMapPinOff } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";

import { EmptyState } from "@/components/common/empty-state";

/** 网址不存在时的界面 (fork), 作为路由的 defaultNotFoundComponent: 侧栏与顶栏照常可用. */
export function NotFound() {
  const { t } = useTranslation("common");
  return (
    <EmptyState
      icon={<IconMapPinOff size={32} stroke={1.5} />}
      message={t("notFound.message")}
      action={
        <Button component={Link} to="/meta" size="xs" variant="default">
          {t("notFound.toLibrary")}
        </Button>
      }
    />
  );
}
