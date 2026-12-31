// (fork) 片库与演员页的「收藏」按钮: 按下只显示收藏的内容, 再按一次显示全部. 放在视图切换右边.
import { Button } from "@mantine/core";
import { IconStar } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import { toneColor } from "@/lib/ui-colors";

export function FavoriteToggle({
  active,
  onChange,
}: {
  active: boolean;
  onChange: (active: boolean) => void;
}) {
  const { t } = useTranslation("metadata");
  return (
    <Button
      variant={active ? "light" : "default"}
      color={active ? toneColor("warning") : undefined}
      aria-pressed={active}
      leftSection={<IconStar size={16} fill={active ? "currentColor" : "none"} />}
      onClick={() => onChange(!active)}
    >
      {t("libraryShelf.favoriteToggle")}
    </Button>
  );
}
