# 论坛下载

(fork) 到论坛 (x1080x / x999x) 按番号搜帖, 下载帖子的第一个附件 (几 KB 的压缩包), 抽出里面的下载链接, 放进「链接清单」页. 只用用户自己的账号, 不下载影片本身, 不自动打开或提交任何链接. 总开关 `forum.enabled` 默认关.

## 模块与边界

- 逻辑在 `forum/`, 任务处理器 `handlers/forum_search.py`, 接口 `api/routes/forum.py` (前缀 `/forum`), 三张表 `forum_resources` / `forum_links` / `forum_tracking` (迁移与模型见 [database.md](database.md) 的约定).
- 纯逻辑与浏览器隔离: 页面解析 (`parse.py`)、下载物解析 (`extract.py`)、排期 (`plan.py`)、执行器 (`executor.py`) 只依赖 `gateway.py` 的协议; 真实浏览器实现在 `browser.py`, 测试全部用假实现. 本功能的测试不访问外站、不启动真实浏览器.
- 下载物当不可信数据: 附件有大小上限; 压缩包限条目数、单文件与总解压大小, 只读 `.txt` / `.png` / `.jpg`, 路径穿越与加密条目忽略; 落盘文件名经 `safe_filename`; 图片接口只放行 `<data_dir>/forum-downloads` 下的 png / jpg.

## 登录与浏览器

- 站点有人机验证, 只能用真实浏览器 (camoufox) 过, 配置目录固定在数据目录下. 后台任务默认 `window_mode=offscreen`: 有窗口但放在屏幕外 (往配置目录的 `xulstore.json` 写窗口位置); Linux 无显示时用虚拟显示. 无头模式多半过不了验证.
- 登录窗口复用 `LoginWindowManager`, 只做了向后兼容的扩展: `LoginForm.form_optional` (表单找不到不判失败)、`launcher` 与 `login_check` 两个可注入参数. JavLibrary 的行为不变. 登录窗口固定可见; 账号密码由登录窗口自动预填, 人机验证和点登录由用户完成, 后台任务从不输入账号密码.
- 浏览器配置目录用 `ProfileLock` 互斥: 登录窗口抢不到时返回 409 `browser_busy`, 后台任务抢不到时跳过本次 (`BROWSER_BUSY`).
- 登录状态落盘 `<data_dir>/forum-state.json` (状态与最近登录时间, 不含账号密码与 cookie). 登录失效发告警 `forum_login_required`, 人机验证过不去发 `forum_challenge_required`, 二者都使整个任务立即停止, 不重试.

## 排期与配额

- 追踪来源: 每次任务开始从 `javlibrary_wanted` 同步 (发售日取 `Metadata.release`), 另有用户手动添加的番号. 想要项: 发售日 +7 天首搜, 每 7 天一次, 发售日 +90 天截止, 加入时已过期的不搜; 发售日未知与手动项: 加入即搜, 每 7 天一次, +90 天截止. 截止当天最后搜一次.
- 每个板块每天的下载次数由站方限制, `forum.daily_limit_per_board` 是自留余量; 配额用完或失败的帖子次日北京时间 0 点后重搜. 定时 `forum/auto.py` 每天北京时间 0:10 入队 (总开关关则不入队).
- 「找到」以该番号至少有一条链接为准, 否则记 `no_links` 继续每周搜. 候选帖不按板块过滤, 字幕板块的帖子也会消耗次数.
- 两次请求之间随机等待 `request_gap_min_s` 到 `request_gap_max_s` 秒.

## 任务与接口

- 任务 `FORUM_SEARCH`, 并发 1, 只经 `POST /forum/run` 与 `POST /forum/tracking` 提交, 不进通用提交入口 (`TaskSubmission`).
- 接口: 登录窗口 (`/forum/login` 的 GET / POST / DELETE)、`GET /forum/status`、`POST /forum/run`、追踪列表 (`/forum/tracking`)、链接列表 (`GET /forum/links`, 支持按番号、来源筛选与「只留第一个有结果的来源」) 与二维码图片 (`/forum/links/{id}/image`).
- 来源优先级 `forum.source_priority` 决定「只显示第一个有结果的源」的取舍, 前端设置里可拖动排序.

## 前端

- 设置页「论坛下载」页顶部是 `components/forum/forum-card.tsx` (登录状态与登录按钮、各板块今日次数、立即搜索、追踪统计、最近任务), 下面是通用表单; 页面登记在 `settings-layout/layout.ts`, 卡片在 `SECTION_CARDS` 挂接.
- 「链接清单」页 `routes/forum-links.tsx`, 两个标签: 链接 (`forum-links-tab.tsx`) 与追踪列表 (`forum-tracking-tab.tsx`), 导航项在 `layout/app-shell.tsx`.
