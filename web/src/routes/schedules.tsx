// (fork) 旧地址: 定时任务已并入任务页的「定时任务」分页, 保留地址并带着原有 search 参数重定向.
import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/schedules")({
  beforeLoad: ({ location }) => {
    throw redirect({
      to: "/tasks",
      search: { ...(location.search as Record<string, unknown>), tab: "schedules" } as never,
      replace: true,
    });
  },
});
