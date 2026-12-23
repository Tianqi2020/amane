// (fork) 「去执行」直达: 从设置页的区块跳到执行该功能的页面 (设置在这里, 按钮在那里).
import { Button } from "@mantine/core";
import { IconExternalLink } from "@tabler/icons-react";
import { useNavigate } from "@tanstack/react-router";

export type ActionTarget =
  | { to: "/system"; tab: "logs" | "network" }
  | { to: "/data"; tab: "usage" | "trash" }
  | { to: "/settings"; section: string }
  | { to: "/forum-links" }
  | { to: "/actors" }
  | { to: "/catalog/$kind"; kind: "studio" | "publisher" | "tag" | "series" | "director" }
  | { to: "/nfo-reviews"; tab: "unmask" | "facetDedup" };

interface ActionLinkProps {
  target: ActionTarget;
  /** 按钮文字: 写明去哪里做什么 (如「到片商分类页查找重复」). */
  label: string;
}

export function ActionLink({ target, label }: ActionLinkProps) {
  const navigate = useNavigate();
  const go = () => {
    switch (target.to) {
      case "/catalog/$kind":
        void navigate({ to: "/catalog/$kind", params: { kind: target.kind } });
        return;
      case "/system":
        void navigate({ to: "/system", search: { tab: target.tab } });
        return;
      case "/settings":
        void navigate({ to: "/settings", search: { section: target.section } });
        return;
      case "/data":
        void navigate({ to: "/data", search: { tab: target.tab } });
        return;
      case "/nfo-reviews":
        void navigate({ to: "/nfo-reviews", search: { tab: target.tab } });
        return;
      default:
        void navigate({ to: target.to });
    }
  };
  return (
    <Button
      size="compact-xs"
      variant="light"
      leftSection={<IconExternalLink size={14} />}
      data-action-link={target.to}
      onClick={go}
      style={{ flexShrink: 0 }}
    >
      {label}
    </Button>
  );
}
