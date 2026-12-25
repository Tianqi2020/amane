// (fork) 「设置」直达: 从功能页跳到设置页的对应分页 (`/settings?section=<页 id>`), 页 id 见 settings-layout/layout.ts.
// 图标版 (齿轮 + 悬浮说明) 放在工具栏 / 行动作旁; 文字版 (compact-xs subtle) 放在说明文字或表格行里.
import { Button } from "@mantine/core";
import { IconSettings } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";

interface SettingsLinkProps {
  /** 设置分页 id (layout.ts 里的 `id`, 即网址参数 `?section=`). */
  section: string;
  /** 页内的块锚点. */
  block?: string;
  /** (fork) 设置路径: 账号页据此展开那一行. */
  field?: string;
  /** 悬浮说明 / 按钮文字; 缺省「设置」. 说明具体去哪一页时传入 (如「重名查重设置」). */
  label?: string;
  /** icon: 齿轮图标按钮 (36px 工具栏档); text: compact-xs 文字按钮. */
  variant?: "icon" | "text";
}

export function SettingsLink({
  section,
  block,
  field,
  label,
  variant = "icon",
}: SettingsLinkProps) {
  const { t } = useTranslation("common");
  const navigate = useNavigate();
  const text = label ?? t("settingsLink.open");
  const go = () => void navigate({ to: "/settings", search: { section, block, field } });
  if (variant === "text") {
    return (
      <Button
        size="compact-xs"
        variant="subtle"
        leftSection={<IconSettings size={14} />}
        data-settings-link={section}
        onClick={go}
        style={{ flexShrink: 0 }}
      >
        {text}
      </Button>
    );
  }
  return (
    <HintedActionIcon
      variant="default"
      size={36}
      label={text}
      data-settings-link={section}
      onClick={go}
    >
      <IconSettings size={16} />
    </HintedActionIcon>
  );
}
