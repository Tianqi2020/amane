// (fork) 每部影片的「想要」: 加入 / 移出下载列表 (和「加入下载」是同一个清单); 已经拥有的不能标.
import { Menu } from "@mantine/core";
import { IconBookmark, IconBookmarkFilled } from "@tabler/icons-react";
import { useTranslation } from "react-i18next";
import type { MetadataListItem } from "@/client/types.gen";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { useDownloadActions } from "@/components/downloads/use-download-actions";

type Item = Pick<MetadataListItem, "number" | "is_wanted" | "is_owned">;

function useWanted(item: Item) {
  const { t } = useTranslation("metadata");
  const actions = useDownloadActions("wanted");
  const wanted = item.is_wanted === true;
  const owned = !wanted && item.is_owned === true;
  return {
    wanted,
    owned,
    label: owned ? t("wanted.owned") : wanted ? t("wanted.remove") : t("wanted.add"),
    pending: actions.adding || actions.canceling,
    toggle: () => void (wanted ? actions.cancel([item.number]) : actions.add([item.number])),
  };
}

export function WantedButton({ item, compact = false }: { item: Item; compact?: boolean }) {
  const { wanted, owned, label, pending, toggle } = useWanted(item);
  const size = compact ? 16 : 20;
  return (
    <HintedActionIcon
      variant="subtle"
      label={label}
      aria-pressed={wanted}
      disabled={owned}
      loading={pending}
      onClick={toggle}
    >
      {wanted ? <IconBookmarkFilled size={size} /> : <IconBookmark size={size} />}
    </HintedActionIcon>
  );
}

export function WantedMenuItem({ item }: { item: Item }) {
  const { wanted, owned, label, toggle } = useWanted(item);
  return (
    <Menu.Item
      leftSection={wanted ? <IconBookmarkFilled size={14} /> : <IconBookmark size={14} />}
      disabled={owned}
      onClick={toggle}
    >
      {label}
    </Menu.Item>
  );
}
