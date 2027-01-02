/** (fork) 跳到一条设置搜索结果; 设置页与顶栏搜索共用. */
import { useNavigate } from "@tanstack/react-router";
import type { SettingsHitTarget } from "./settings-search";

export function useOpenSetting(): (target: SettingsHitTarget) => void {
  const navigate = useNavigate();
  return (target) => {
    if (target.to === "/settings") void navigate({ to: "/settings", search: target.search });
    else void navigate({ to: "/feeds/sources", search: target.search });
  };
}
