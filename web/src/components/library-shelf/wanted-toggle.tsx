// (fork) 片库的「想要」按钮: 按下只显示想要 (下载列表里进行中) 的影片, 再按一次显示全部. 放在收藏按钮右边.
import { Button } from "@mantine/core";
import { IconBookmark } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";

export function WantedToggle({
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
      aria-pressed={active}
      leftSection={<IconBookmark size={16} fill={active ? "currentColor" : "none"} />}
      onClick={() => onChange(!active)}
    >
      {t("libraryShelf.wantedToggle")}
    </Button>
  );
}
