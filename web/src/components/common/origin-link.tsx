// (fork) 从功能页 (审核、任务、订阅……) 链到影片 / 演员详情: 地址带上本页的位置作为 `from`,
// 详情页面包屑据此指回来处. 片库、演员、分类自己的列表点进详情不用它.
import { Link } from "@tanstack/react-router";
import type { CSSProperties, MouseEventHandler, ReactNode } from "react";
import { useFromHere } from "@/lib/origin";

interface OriginLinkProps {
  kind: "meta" | "actor";
  id: number | string;
  style?: CSSProperties;
  onClick?: MouseEventHandler<HTMLAnchorElement>;
  children: ReactNode;
}

export function OriginLink({ kind, id, style, onClick, children }: OriginLinkProps) {
  const from = useFromHere();
  if (kind === "actor") {
    return (
      <Link
        to="/actors/$actorId"
        params={{ actorId: String(id) }}
        search={from}
        style={style}
        onClick={onClick}
      >
        {children}
      </Link>
    );
  }
  return (
    <Link
      to="/meta/$metadataId"
      params={{ metadataId: String(id) }}
      search={from}
      style={style}
      onClick={onClick}
    >
      {children}
    </Link>
  );
}
