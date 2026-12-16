// (fork) 任务页的视图切换: 按请求 / 全部任务 / 定时任务. 定时任务原是独立页面, 现作为任务页的一个分页 (`/tasks?tab=schedules`).
import { useNavigate } from "@tanstack/react-router";
import { useTranslation } from "react-i18next";
import { EnumToggle } from "@/components/common/enum-toggle";

const VIEW_OPTIONS = ["groups", "tasks", "schedules"] as const;
type TaskView = (typeof VIEW_OPTIONS)[number];

export function TaskViewSwitch({ current }: { current: TaskView }) {
  const { t } = useTranslation(["tasks", "common"]);
  const navigate = useNavigate({ from: "/tasks" });
  const labels: Record<TaskView, string> = {
    groups: t("tasks:groups.viewGroups"),
    tasks: t("tasks:groups.viewTasks"),
    schedules: t("common:nav.schedules"),
  };
  return (
    <EnumToggle
      options={VIEW_OPTIONS}
      value={current}
      getLabel={(v) => labels[v]}
      onChange={(next) => {
        if (next === "schedules") {
          void navigate({ to: "/tasks", search: { tab: "schedules" } });
          return;
        }
        void navigate({
          to: "/tasks",
          search: (prev) => ({
            ...prev,
            view: next,
            page: 1,
            groupStatus: undefined,
            tab: undefined,
          }),
        });
      }}
    />
  );
}
