// (fork) 页面内容已并入「任务」的分页, 地址由 lib/moved-pages.ts 转走, 不会渲染到这里.
// 文件留着: 上游代码与文档里到 /schedules 的链接照常通过类型检查.
import { createFileRoute } from "@tanstack/react-router";

export const Route = createFileRoute("/schedules")({});
