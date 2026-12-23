// (fork) 页面内容已并入「设置 › 账号与密钥」与「日志与数据」, 地址由 lib/moved-pages.ts 转走, 不会渲染到这里.
// 文件留着: 收藏的旧地址要先有这个路由, 根路由才会去查跳转表.
import { createFileRoute } from "@tanstack/react-router";

export const Route = createFileRoute("/system")({});
