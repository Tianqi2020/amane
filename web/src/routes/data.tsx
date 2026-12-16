// (fork) 旧地址: 数据管理已并入「系统」页, 保留地址并带着原有 search 参数重定向.
import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/data")({
  beforeLoad: ({ location }) => {
    throw redirect({
      to: "/system",
      search: { ...(location.search as Record<string, unknown>), tab: "data" } as never,
      replace: true,
    });
  },
});
