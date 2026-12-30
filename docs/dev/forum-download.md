# 论坛下载

(fork) 到论坛 (x1080x / x999x) 按番号搜帖, 下载帖子的第一个附件 (几 KB 的压缩包), 抽出里面的下载链接, 放进「下载」页. 只用用户自己的账号, 不下载影片本身, 不自动打开或提交任何链接 (用户在下载列表里点了才交给 115 云下载, 见 [cloud115.md](cloud115.md)). 总开关 `forum.enabled` 默认关.

## 模块与边界

- 逻辑在 `forum/`, 任务处理器 `handlers/forum_search.py`, 接口 `api/routes/forum.py` (前缀 `/forum`), 三张表 `forum_resources` / `forum_links` / `forum_tracking` (迁移与模型见 [database.md](database.md) 的约定).
- 纯逻辑与浏览器隔离: 页面解析 (`parse.py`)、下载物解析 (`extract.py`)、排期 (`plan.py`)、执行器 (`executor.py`) 只依赖 `gateway.py` 的协议; 真实浏览器实现在 `browser.py`, 测试全部用假实现. 本功能的测试不访问外站、不启动真实浏览器.
- 下载物当不可信数据: 附件上限 2 MB (论坛的链接附件只有几 KB); 压缩包打开前先读文件尾的条目数, 超限直接拒绝, 再限条目数、单文件与总解压大小, 只读 `.txt` / `.png` / `.jpg`, 路径穿越与加密条目忽略; 压缩包本身损坏 (任何异常) 记 `archive_bad_archive`, 单个条目损坏只丢该条目, 解析出任何意外都只记 `archive_error`, 帖子照样记为已下载 (次数已扣, 不会明天重复下载); 落盘文件名经 `safe_filename`; 图片接口只放行 `<data_dir>/forum-downloads` 下的 png / jpg.

## 登录与浏览器

- 站点有人机验证, 现在用本机的真实浏览器 (camoufox) 打开, 配置目录固定在数据目录下. 验证页内嵌 Cloudflare Turnstile, 2026-12-16、17 的本机试验: 窗口可见时 3 次约 10 秒通过; 屏外 1 次、隐藏桌面 4 次停在勾选框, 当时没有人点; 过了之后站方给约 30 分钟通行状态, 之后窗口挪到屏外继续翻页不再验证. 后台任务默认 `window_mode=offscreen`, Windows 上的做法 (`offscreen.py`, 其它系统或 `visible` / `headless` 不起守护): 启动前往配置目录的 `xulstore.json` 写主屏工作区 (`SPI_GETWORKAREA`) 右下角 680x520, 窗口开在角落; 守护 (独立线程, 浏览器关闭时停止) 先「保持」不挪, `ForumBrowser` 在页面通过验证 (或本来就不是验证页) 后 `release`, 守护才用 `SetWindowPos` (`SWP_NOACTIVATE`) 把窗口挪到 (-32000, -32000); 放行过之后 (通过验证、或导航失败时放行) 又出验证页 (通行状态过期) 不再把窗口挪回角落, 而是在适合启动时关浏览器、同一任务里重启一次 (每个任务最多一次, 再遇到 `CHALLENGE_REQUIRED`), 不适合就推迟; 重启时配置目录的锁还没放开导致起不来, 隔 2 秒重试, 共 3 次, 仍失败才 `BROWSER_UNAVAILABLE`. 守护只处理本进程后代里 `camoufox.exe` 且命令行含**本次配置目录** (绝对路径, 按路径边界匹配) 的窗口 (进程号缓存, 只在头几秒 / 找不到窗口 / 每 3 秒重新枚举, 平时每 80 ms 只跑 `EnumWindows`, 稳定后 0.25 秒); 挪不走时记 warning 并退避重试. 浏览器启动会抢前台 (去掉 `-foreground` 也一样, 实测没有办法还回焦点), 所以不还焦点, 改为**只在用户空闲时启动**: `offscreen.launch_blocker` 判「适不适合启动」(只对 Windows + offscreen, 设置 `forum.idle_minutes` 默认 10, 0 = 只不比较空闲时长, 锁屏 / 全屏照常判): 锁屏 / 屏保 / 输入桌面不是 Default / `QUNS_NOT_PRESENT` -> `SCREEN_LOCKED`, 全屏 / 演示 / `QUNS_BUSY` 或 `GetLastInputInfo` 空闲不足 / 读不到 -> `USER_ACTIVE`, 都不启动浏览器 (真机的锁屏、全屏场景没实测, 拿不准一律推迟), 任务以该原因结束 (成功、`skipped` 写明推迟, 界面黄色提示), 并让 `ForumHub.defer_retry` 记下 15 分钟后重试, `forum/auto.py` 的 `tick` 到点先再判一次「适不适合启动」, 不适合只把重试时刻往后推, 适合才入队 (入队成功才清重试时刻; 手动「立即搜索」也走这条), 到下一个 cron 触发时刻为止; `/forum/status` 带 `retry_at`; 重试时刻与连续推迟的起点落在 `forum-state.json` (`retry_at` / `deferred_since`), 重启后读回, 已过期的下一次 `tick` 照常处理; 推迟 (含原因与重试时刻)、到点重试、重试被清 (关总开关 / 入队成功 / 下一次定时取代 / 处理器确认没被推迟) 都记 info 日志; 连续推迟超过 24 小时记一次 warning (多半是非交互会话或读不到输入桌面); 手动搜索也要等离开电脑才会跑. 无头模式没有单独测清. Linux 无显示时用虚拟显示.
- 登录窗口复用 `LoginWindowManager`, 只做了向后兼容的扩展: `LoginForm.form_optional` (表单找不到不判失败)、`launcher` 与 `login_check` 两个可注入参数. JavLibrary 的行为不变. 登录窗口固定可见; 账号密码由登录窗口自动预填, 后台任务从不输入账号密码.
- 浏览器配置目录用 `ProfileLock` 互斥: 登录窗口抢不到时返回 409 `browser_busy`, 后台任务抢不到时跳过本次 (`BROWSER_BUSY`; 任务结果带 `skipped` 与 `stopped=browser_busy`, 界面用黄色提示, 不显示成无事发生). 启动浏览器途中被取消也会关浏览器并放锁.
- 只有明确证据才判登录失效: 页面带「請先登入」, 或会员接口 401 / 200 但无会员 `id`. 接口读不到 (异常、状态 0、5xx) 与页面读取失败都只是这一项失败.
- **百度二维码转链接**: `baidu_qr` 行的图片用 `zxing-cpp` (纯 wheel, 无系统依赖) 解码 (`forum/qr_decode.py`), 结果存在 `forum_links.decode_status` (`ok` / `failed` / `rejected`, 空 = 没解过) / `decoded_url` / `decoded_code` (迁移只加列). 只采用 `pan.baidu.com` / `yun.baidu.com` 的 http(s) 链接 (无账号口令、无端口); 提取码取链接的 `pwd` (四位字母数字). 二维码内容不可信: 只当文本存, 不请求, 界面只显示 + 复制, 不做成可点链接; 没采用的 (读不出 / 别的域名 / 不是链接) 记 info 日志, 只写原因与链接 id (入库时还没有 id, 写帖子与图片名), 不写解出的内容. 新行在 `ingest.store_extraction` 写图片时就解; 存量行 (`decode_status` 为空) 在读 `/forum/links` 时补解 (`forum/qr_links.decode_pending`, 只读 `forum-downloads` 下的本地图片, 一次最多 200 行), 解过的 (失败的也标记) 不再解, 图片原样保留. 选在读清单时补而不是任务开头, 因为总开关关着时也要能看到存量结果. 来源排序与 `first_only` 仍按 `baidu_qr` 的位置.
- 登录状态落盘 `<data_dir>/forum-state.json` (状态、最近登录时间与推迟后的重试时刻, 不含账号密码与 cookie). 登录失效发告警 `forum_login_required`, 人机验证过不去发 `forum_challenge_required`, 二者都使整个任务立即停止, 不重试.

## 下载与付费保护

- **钱**: 只点「要点的那个按钮」写着「按次數下載」的附件 (价目表 `.price-tiers` 里的「額度免費」是给所有身份看的, 只当旁证). 免费要同时满足: 同一个附件块里 `.file-get button` 恰好 1 个、按钮文字含「按次數下載」且没有任何点数 / 付费 / 升级字样 (`\d+\s*[點点]`、「點數 / 点数」、「扣點 / 扣点」、「原價 / 積分 / 購買 / 使用點」、「升級 / 升级」任一出现就不算免费; 单独一个「扣」字不算付费证据, 但「按次數下載」旁带「扣」仍不点). 「按次數下載」又带这些字样的 (如「按次數下載（需 4 點）」「按次數下載(扣1次)」「升級會員後按次數下載」) 自相矛盾, 判 unknown (不点、不记终态); 只有付费信号、没有「按次數下載」才判 paid、文件信息行没有付费字样 (点数价与上面那些词) 且整块文字里没有「N 點下載」(整块不查其余词: 价目表里给别的身份看的「原價」不算)、附件区能解析出**本版今日剩餘 N** 且 N>0 (只认 `本版今日剩[餘余]` 后面的数字, 不取整段第一个数字: 「每日 60 次」「12/16」「已用 3 次」不当剩余次数; 取不到当判断不了). 多个附件取第一个这样的, 判定与点击是同一个 slot. 点击选择器限定在 `section#thread-attachments` 里, 点击前再用 `locator` 核对恰好命中 1 个且文字仍是免费写法 (静态解析说免费、实时按钮不是 → `quota_unknown`, 不记付费终态), 读页面前先等按钮文字出现. 分类: 要点的按钮本身写着付费、且所有附件都是这样 → `rejected="paid_attachment"` (终态, 不扣次数, 不重试, 不算错误, 计入 `skipped_paid`); 付费证据只出现在文件信息行或整块文字里的, 或多附件里只有部分有付费按钮 → 判断不了; 按钮写明没有下载权限 (「無下載資格」「升級」类, 没有「按次數下載」字样) 且其余附件也都付费 / 没权限 → `rejected="no_permission"`: **不是终态**, 不写 `downloaded_at`, 只把 `last_error` 记为 `no_permission`, 不算连续失败, 该番号按每周重试 (和 `quota_unknown` 一样记 `no_links`), 任务结果单独计 `skipped_no_permission` (任务面板「没有下载资格」); 页面写明剩余 0 → 按配额跳过 (排在付费判断之前, 执行器把这个次数池记成已用满); 其余判断不了 → 不点、不记 `downloaded_at`, 记 `quota_unknown` (日志 warning), 下次搜索再处理 (另: 本次任务会员页没读到任何板块时, 所有付费判定都降为 `quota_unknown`, 不记 `paid_attachment` 终态, 因为会员到期时免费板块也可能显示点数价): 一个番号的候选全是 `quota_unknown` 时每周重试一次 (不是每天), 混有别的失败仍按次日重试. 点击后若出现可见的弹窗 (`dialog[open]` / `[role=dialog]` / `[role=alertdialog]` / `[aria-modal=true]`; 关着的 `<dialog>` 不算) 而没有下载, 不点弹窗里的任何按钮, 按 Escape 关掉, 记 `download_failed` (日志 `dialog_appeared=True`).
- 会员页 `/passes` 的次数数据是页面载入后才内嵌的: 等到页面含 `wallet?downloads=1` (最多 20 秒) 再读; 没读到次数时各板块上限与剩余是 `null` (界面显示「未知」).
- **预检**: 候选帖所在板块的今日次数 (按次数池) 已用完, 就不打开页面, 直接推迟到明天 (正文帖也一样; 板块次数用完的帖不会因为正文里有链接而继续处理).
- 附件类型: zip (抽 `.txt` 里的链接、百度二维码图片、字幕文件 `.srt .ass .ssa .vtt .sub`)、纯文本、`.torrent` (最小 bencode 解析取 infohash, 生成磁力链接 `ForumSource.MAGNET`; 解析不了记 `torrent_unparsable`)、字幕文件本身.
- 没有附件区的帖 (如 BT 綜合區, 磁力写在正文): 附件区等待超时或附件区为空时, 只解析第一楼 (`article#first-post .post-text`) 的正文, 抽出链接就入库 (不点任何东西、不扣次数); 回复、导航、签名里的链接不收; 没有链接才是 `no_attachment`.
- **外挂字幕优先** (用户 12-16): 板块名是「外挂字幕 / 外掛字幕」的候选帖先下载 (别的板块名里带「字幕」二字的不算); 字幕文件作为来源 `subtitle` 入库 (值是 `forum-downloads` 下的相对路径), 接口 `GET /forum/links/{id}/file` 下载 (`attachment`, 防穿越, 只放行字幕后缀); 建议文件名: 片库里已有这个番号的影片 (只读 `media_files`, 不含失败 / 跳过的文件, 分段片去掉 `-cd1` 这类段号) 就用其视频文件名 + 字幕后缀, 否则规范番号 + 后缀 (非 ASCII 字符写 RFC 5987 `filename*`, 磁盘上仍是安全文件名). 链接清单里带字幕文件的帖子的链接 (字幕、同帖的视频地址与磁力) 排在最前, `first_only` 时字幕文件一律保留、其余来源优先从带字幕的帖子里取.
- **存量补处理** (`backfill.py`, 只读本地文件, 不联网): 每次论坛任务开头 (手动「立即搜索」或定时) 对已下载的 `.torrent` / zip 按现行规则重抽 (补磁力与字幕), 每个资源目录写标记文件 `.reprocessed-v1` 后不再重读 (下载入库时也是入库之后才写标记, 写失败 `OSError` 只记 warning, 不让入库失败), 抽规则再变时改版本号即可重跑. 没有附件区的帖要重新打开页面: 这类资源 (`last_error=no_attachment`, 没记 `downloaded_at`) 下次被搜到时本来就会再处理一次.

## 排期与配额

- 追踪来源: 每次任务开始从 `javlibrary_wanted` 同步 (发售日取 `Metadata.release`), 另有用户手动添加的番号. 想要表为空时不删任何想要来源的追踪项 (从没同步过或同步异常得到空表); 想要来源的项不能手动删除 (接口 409, 要在 JavLibrary 上取消想要). 想要项: 发售日 +7 天首搜, 每 7 天一次 (下次时间对齐到北京时间日界, 即第 7 个 0 点, 免得执行时刻晚于入队时刻而每 8 天才搜一次), 发售日 +90 天截止, 加入时已过期的不搜; 发售日未知与手动项: 加入即搜, 每 7 天一次, +90 天截止. 截止当天最后搜一次.
- 每个板块每天的下载次数由站方限制, `forum.daily_limit_per_board` 是自留余量; 配额用完或失败的帖子次日北京时间 0 点后重搜. `daily_limit_per_board` 为 0 = 不下载也不搜索: 任务直接跳过 (`skipped`), 不发请求, 追踪项不变. 同一次数池的几个板块共用已用次数, 按池记. 定时 `forum/auto.py` 按设置 `forum.cron` (UTC 5 段, 默认 `10 16 * * *` = 北京时间每天 0:10) 入队, 总开关关则不入队, 改了 cron 马上重算.
- **停止条件按目标判断** (用户 12-19, `forum/target.py`): 设置 `forum.stop_min_quality` (默认 1080P) 与 `forum.stop_require_subtitle` (默认开) 一起定义「够了」. 论坛链接: 要有一条视频来源链接 (磁力 / ed2k / 网盘, 不含外挂字幕文件) 所在帖子的标题清晰度不低于目标 (标题没标清晰度算未知, 不达标); 要字幕时还要「有外挂字幕文件」或视频帖标题标明中字. 达标记 `found` 并停止; 找到了但不达标记 `below_target`, 保留已抽出的链接并继续每周搜到截止. 没有链接仍记 `no_links`.
- **片库达标自动停** (`downloads/service.py::reconcile`, 每次论坛任务开头与每 10 分钟各跑一次): 片库里这部片的视频实测高度 (读不出取 `definition`) 达到目标且 (要字幕时) 有中字, 追踪项记 `found` / `in_library` 并停止; 没达到的继续追 (升级用). 存量: 以前「找到任何链接就停」留下的 `found` 项, 画质或字幕不达标且 `stop_after` 未过的, 对账时由程序重开继续搜 (`below_target`); 已过期的不动. 弃置的片不算在库.
- 追踪来源还有 `download` (下载列表交来的, 见 [downloads.md](downloads.md)): 不能在追踪列表里删 (接口 409, 要在下载列表里取消); 取消 / 完成时还原接管前的来源 (`wanted` / `manual`) 或删除追踪项, 已抽出的链接保留. 论坛任务收尾只更新排期字段 (`forum_tracking_update`), 不整行写回, 免得覆盖用户期间的改动, 行被删了也不会建回来.
- 「找到」的旧口径 (至少有一条链接) 已被上面的停止条件取代. 候选帖不按板块过滤, 字幕板块的帖子也会消耗次数.
- 两次请求之间随机等待 `request_gap_min_s` 到 `request_gap_max_s` 秒.
- 搜索词里的 `-` 一律换成空格 (`SSIS-961` 搜 `SSIS 961`, 只搜这一种写法; 用户 12-18 定). x1080x 与 x999x 是同一个 `ForumBrowser`、同一条搜索路径 (只有 `base_url` 不同), 没有按站区分的开关, 所以两站一起改. 结果与番号的比对仍按原写法 (标题里带 `-` 的帖照样认得).
- 搜索冷却 (站方每搜一次要等 30 秒到 2 分钟): 两次搜索之间至少隔 `search_min_interval_s` (默认 30 秒); 识别到冷却 (HTTP 429 / `Retry-After`, 或页面一小段文字里同时有「搜尋 / 搜索」「稍後 / 請等待 …」「秒」) 就等页面写的秒数加 5 秒余量 (没写秒数等 `search_cooldown_default_s`, 默认 120; 封顶 `search_cooldown_max_s`, 默认 180), 同一查询只重试一次; 再冷却记 `search_cooldown` 失败, 不当成「没有结果」. **提示的真实文字未实测, 按通用规则识别**, 下次真实搜索时看日志里 `forum search cooldown` (带秒数与命中的规则) 核对.

## 任务与接口

- 任务 `FORUM_SEARCH`, 并发 1, 只经 `POST /forum/run` 与 `POST /forum/tracking` 提交, 不进通用提交入口 (`TaskSubmission`).
- 接口: 登录窗口 (`/forum/login` 的 GET / POST / DELETE)、`GET /forum/status`、`POST /forum/run`、追踪列表 (`/forum/tracking`)、链接列表 (`GET /forum/links`, 支持按番号、来源筛选与「只留第一个有结果的来源」; 同番号不同帖子里的同一链接只列一条, 别的帖子记在 `also_in`; 先按原顺序按番号分组, 只在每个番号组内部把字幕帖排前, 番号先后顺序不变) 与二维码图片 (`/forum/links/{id}/image`).
- `/forum/status` 不返回论坛地址 (它是 x-secret 字段). 来源优先级 `forum.source_priority` 决定「只显示第一个有结果的源」的取舍, 前端设置里可拖动排序.

## 前端

- 设置页「论坛下载」页顶部是 `components/forum/forum-card.tsx` (登录状态与去账号页的链接 (登录按钮只在「账号与密钥」的连接表里)、各板块今日次数、立即搜索、追踪统计、最近任务), 下面是通用表单; 页面登记在 `settings-layout/layout.ts`, 卡片在 `SECTION_CARDS` 挂接.
- 「下载」页 `routes/forum-links.tsx` (页头与分页切换在路由页渲染一次, 标签内容用 `TabToolbar` + `ListToolbar`), 两个标签: 链接 (`forum-links-tab.tsx`) 与追踪列表 (`forum-tracking-tab.tsx`), 导航项在 `layout/app-shell.tsx`.
- **帖子顺序与清晰度** (用户 12-17): `forum.post_order` (`quality_first` 默认 / `subtitle_first`; 同清晰度时有外挂字幕的帖子仍在前, 字幕文件任何顺序下都保留) 与 `forum.quality_priority` (有序, 默认 8K_60FPS > 8K > 4K_60FPS > 4K > 1440P/2K_60FPS > 1440P/2K > 1080P_60FPS > 1080P > 720P_60FPS > 720P > 未知; 旧设置里没列出的新档按默认位置插入) 决定链接清单里同一番号的帖子顺序 (`forum/ranking.py::order_links`, 帖子内仍按 `source_priority`); 清晰度由 `forum/quality.py::parse_quality` 从帖子标题解析 (数字档必须带 `p` / `i`, 裸 `1080` / `720` 不认, 免得和番号混; 字母前缀如 `HD1080P` 放行; `4K60FPS` / `1080P60FPS` / `60幀` 都认), 接口每条链接带 `quality`. `first_only` 时字幕文件一律保留, 其余来源取排最前且有非字幕链接的帖子. 打开原帖: 界面按钮指向 `GET /forum/resources/{id}/open` (302 到 `base_url` + `/resources/<id>`, 帖子不在库里 404, `base_url` 为空 409); 论坛地址是 x-secret 字段, 链接列表与 `/forum/status` 都不返回它; 链接旁按所属帖子的 `quality` 显示清晰度徽章 (`unknown` 不显示).
