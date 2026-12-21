// (fork) 旧地址: 来源追溯已并入「系统」页, 保留地址并带着原有查询参数重定向 (查询条件照样生效).
import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/lineage")({
  beforeLoad: ({ location }) => {
    throw redirect({
      to: "/system",
      search: { ...(location.search as Record<string, unknown>), tab: "lineage" } as never,
      replace: true,
    });
  },
});
