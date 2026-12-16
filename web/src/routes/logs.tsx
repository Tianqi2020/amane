// (fork) 旧地址: 日志已并入「系统」页, 保留地址并带着原有 search 参数重定向.
import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/logs")({
  beforeLoad: ({ location }) => {
    throw redirect({
      to: "/system",
      search: { ...(location.search as Record<string, unknown>), tab: "logs" } as never,
      replace: true,
    });
  },
});
