# JavLibrary 状态同步

(fork) 把片库状态写到 JavLibrary 账号, 并存下账号上的「我想要」清单. 总开关 `javlibrary_sync.enabled` 默认关. 写接口的 `type` 对应关系 (`javlibrary_sync/gateway.py::FAVORITE_TYPE`) 12-15 已按站点影片页脚本 `js/videocensored.min.js` 静态核对: 看过 1、拥有 2、想要 3 (与页面上按钮的排列顺序不同; 之前按顺序推断的 想要 1 / 看过 2 / 拥有 3 全错), 请求体 `type=<type>&targetid=$ajaxid`, 应答 JSON 里 `ERROR` 大于 0 算成功 (`write_succeeded`). 应答可能被浏览器渲染成 `<pre>{json}</pre>` 或 `<html><head></head><body>{json}</body></html>` 的外壳, `write_error_code` 剥掉标签、还原 HTML 实体后取 JSON 对象 (整体必须是一个对象); `ERROR` 为非正数记「站点拒绝」(`site_error_<值>`, 日志里附可读说明 `describe_write_error`). 站点脚本对收藏写接口只分 `ERROR > 0` 成功与其余出错, 脚本里没有 -1 = 未登录的分支 (提示文字在站点语言文件里, 本机取不到, 未核实), 所以 -1 仍按单部失败处理 (连续 5 部即停), 不当作登录失效. 12-15 已对真实账号核对 (SSIS-961, 原本想要 / 看过 / 拥有都没标; 用户同意): 经 clearance 直连加「我想要」应答 `{"ERROR":1,"ID":...}`, 再读详情页为已想要; 撤掉应答 `{"ERROR":1,"DATA":1}`, 再读复原. 所以硬闸 `FAVORITE_TYPE_VERIFIED` 已改为真. 硬闸为假时 (以后若要临时关写入) 任务照常读三份清单、存想要清单、算待办, 但拒绝写入 (停止原因 `params_unverified`, 不算失败), `HttpGateway.write` 自己也拒绝, 界面开关禁用. 同一次核对里改前的写法 (经 solver、cookie 被丢) 得到 `ERROR -1`, 可见 -1 至少包括未登录的情况; 仍按单部失败处理 (连续 5 部即停).

## 规则

| 片库里的片 | 账号上应有 |
|-----------|-----------|
| 有影片记录 (在库、只有资料、弃置) | 已拥有; 已播放的再加看过了 (只加不减: 没播放的不标、账号上已有的不撤) |
| 彻底删除 (账本里有、库里没有、且删除归档里有 `film_deleted` 记录) | 由 `javlibrary_sync.include_deleted` 定: 真 = 只撤账本里记着我们标过、账号上确实还在的「已拥有」, 看过了不撤; 假 = 不动; 空 (默认) = 不处理, 结果里报待决定的数量 |

看过了只按 Emby 播放状态 (用户 12-18): 执行器的 `played_numbers` 回调给出已播放的番号. **目前没有接入 Emby 播放状态的读取** (`media_server.py` 只有人物接口), 回调缺省为空集, 所以同步暂时一部也不会新标「看过了」; 接入播放状态后只需给 `SyncExecutor` 传这个回调.

「我想要」清单只存 (`javlibrary_wanted`), 以账号现状整体对账 (新增记首次看到时间, 不在清单里的删), 只在三份清单都读完后才对账.

## 读与写

- 读: `mv_owned.php` / `mv_watched.php` / `mv_wanted.php`, 每页 20 条, 走 `HttpClient.get_html`, 翻页间隔 `list_interval_*`. 清单页是登录页时停 (`login_lost`). JavLibrary 没声明 `login_cookie_names`, 登录熔断对它不一定生效 (不去猜 cookie 名), 可靠的提示只有任务结果里的「登录已失效, 请点登录」; `release_login` / `trip_login_circuit` 的调用保留, 无害.
- 写: `POST /ajax/ajax_cv_favoriteadd.php` / `ajax_cv_favoriteremove.php`, 表单 `type`、`targetid` (详情页脚本里的 `$ajaxid`). 站点有 Cloudflare, 必须经过滤服务. **登录 cookie 不能经 solver 发** (12-15 查明: 12-15 协调者对真实账号写一次, 应答 `<html><head></head><body>{"ERROR":-1,"ID":""}</body></html>`, 账号没变; 用假 cookie 对公共回显站点实测, solver 的 `request.get` / `request.post` 都不转发 `cookies` 字段, 加 domain、放 Cookie 头也一样, 所以经它发的写请求是未登录状态; 读页面能带上登录态, 是因为 `get_page` 先走「复用 solver 的 cf_clearance 直连」, cookie 放在直连请求里). 因此 `SolverBackend.post_form` 带 cookie 时同样复用 clearance 直连 (curl_cffi, UA / TLS 指纹与 clearance 同族, 带 `X-Requested-With`、`Origin`、`Referer`): 没有 clearance 先让 solver 打开站点首页拿一个; 直连被拦 (403 / 503 / 挑战页) 作废后重新拿一次; 拿不到 (复用被关、熔断、过不了盾) 抛 `CRAWLER_UNAVAILABLE` (停止原因 `solver_unavailable`), 不会发出没有登录态的写请求. 不带 cookie 才用 `request.post` (不用会话). 服务端下发的 Set-Cookie 与读路径一致, 不回写会话. 12-15 已对真实账号验证通过 (见上), 入口 `HttpClient.post_form_via_solver` (返回前对非空正文跑 `classify_block`, 挑战页 / 封禁页抛 `SourceError`); 没配 `network.browser.solver_url` 报 `CRAWLER_UNAVAILABLE`.
- 请求预算与刮削共用 (每小时 / 每天的站点上限, 经 `web.acquire`); 预算用完停在当前位置, 下次接着做.
- 每部片写入前随机等 `interval_min_s`~`interval_max_s`, 同一部的两次写入间隔固定 3 秒. 一部片占一个主机独占段, 覆盖整部片 (取详情页和全部写入); 段内写入间隔会让同站的刮削等 6~12 秒, 这是站点要求写入紧跟自己打开的那一页. 连续 5 部失败即停 (只数 HTTP / 站点类错误; 「没找到」「站内编号取不到」「番号对不上」不计也不清零). 总开关每部片之间重读, 运行中被关掉就停 (`disabled`).

## ajaxid 的来源

按顺序取, 取到即写账本: 账本 -> `Metadata.raw.javlibrary.ajax_id` (爬虫解析详情页时顺手记, 不进聚合) -> 第一层 `sources.db` 页面观测关联的 `raw-pages.db` 详情页原文 (只取没被取代的快照) -> 网络 (已知站内编号开详情页, 否则按番号检索). 站点上找不到的片 7 天内不再搜. 「找不到」只认得出的结果页 (有列表容器、没有对得上的条目) 或番号对不上的详情页; 两种页面都不是 (出错页、改版) 记单部失败 `page_unrecognized`, 按失败退避重试, 不记成站上没有.

**番号核对**: 写接口只认 id, id 对错片会写到别人身上. 所以除检索结果外, 每个来源的 id 都要连同「取到它的详情页上显示的番号」(`#video_id` 下的 `.text`) 一起用 `is_same_number` 口径 (`codes.fold_key`, 与 `crawlers.parsing.fold_number` 一致) 核对: 账本存 `page_number`, 快照取 `raw.javlibrary.number` (片库视图 SQL 与 `facets.py` 一样过滤 `_stale` 与非 released 的 `_identity`), 留存页面与按站内编号开的详情页直接读页面番号. 对不上或缺失就丢弃 (计入 `ajax_discarded`, 账本里的旧 id 会被替换) 并改走检索.

**写后核对**: 每次运行第一部写完后重新打开详情页, 用 `DetailState` 核对对应按钮确实变了、番号也对, 不对停 (`write_unverified`); 核对前不记成「已写成」.

**先记后写**: 每个写请求发出前, 账本先记「准备写」的值 (`owned_pending` / `watched_pending`). 成功 (第一部要核对过) 后写进 `owned` / `watched` 并清掉; 站点明确没执行的失败 (`site_error_*`、408 以外的 4xx、没取到写接口 id、登录失效、401 / 403、被拦、预算用完等) 当场清掉. 超时、5xx、认不出的应答、任务取消、进程被杀时不知道写没写成, 记录留着, 下次读完三份清单先核实: 账号已是准备写的值就认作我们写的 (补进账本, 删片时能撤), 否则丢掉, 要写的照常重写. 账本只认有「准备写」记录的标记, 用户自己在站点上点的不会认成我们写的. 限度: 不知道结果、写请求实际没生效, 而用户在下次同步前自己点了同一个标记时, 分不出来.

**删除刹车**: 一次运行要撤的「删掉的片」超过 `max(20, 账本行数的 5%)` 部就不执行删除, 其余动作照做, 最后以 `delete_spike` 停 (任务失败, 面板告警); 用户在面板点「确认这一批」(`POST /javlibrary-sync/confirm-deletes`, 给这批账本行打 `delete_confirmed`) 后下次才放行. 「删除」的正面证据只认删除归档 (`archive/raw-snapshots-*.jsonl` 里 `reason == film_deleted`, 见 `javlibrary_sync/evidence.py`), 没有归档记录的不算删除. 片已删、账号上也没有标记的账本行在计算动作时清掉 (`Plan.stale_ledger`).

## 存储与任务

- 主库两张表 (迁移 `64785162b6ad`, 「准备写」两列在其后的迁移里加): `javlibrary_sync_entries` (账本: 番号、站内编号、ajaxid 与它的页面番号 `page_number`、我们最后写入的 owned / watched、准备写而结果未知的 `owned_pending` / `watched_pending`、删除批次确认 `delete_confirmed`、最后同步时间与错误类别; 不对 `metadata` 建外键) 与 `javlibrary_wanted`.
- 任务 `JAVLIBRARY_SYNC` (`handlers/javlibrary_sync.py`, 逻辑在 `javlibrary_sync/executor.py`), 并发 1. 定时由 `javlibrary_sync/auto.py` 按设置 `cron` 入队 (本机时间, 重启不补跑); 已有同类任务时不重复入队.
- 日志只写番号、动作、结果类别, 不写 cookie 与页面内容.

## 接口与界面

`/api/javlibrary-sync/`: `GET status` (含 `write_locked`、`test_mode`、`delete_spike`)、`POST run` (关闭或已有任务返回 409)、`PUT include-deleted`、`POST confirm-deletes`、`GET wanted`. 「JavLibrary 同步」界面是「下载」页 (`routes/forum-links.tsx`) 的一个分页, 切过去才挂载: 内容是 `web/src/components/javlibrary-sync/javlibrary-sync-panel.tsx`, 顶部放 `javlibrary-sync-card.tsx` (总开关与「删掉的片」选择在卡片里, 对应字段在通用表单中隐藏), 下面用同一个 `SchemaForm` 渲染设置页登记表 (`settings-layout/layout.ts` 的 `javlibrary_sync` 页) 解析出的字段块, 保存走同一个 `PATCH /api/config`. 登记表里的 `javlibrary_sync` 页仍登记这些字段 (编译期覆盖检查不受影响) 但标 `hidden`: 设置侧栏与分页不显示.

面板只在任务运行时每 5 秒轮询状态, 否则 60 秒; `site_blocked` / `too_many_failures` / `write_unverified` / `delete_spike` 在面板上用醒目告警显示; 测试模式开着时提示「写入外部账号不进测试模式记账, 无法一键还原」(不拒绝运行).

## 登录窗口 (`net/login_window.py`)

站点设置里的「登录」用 camoufox 持久配置目录 (`browser-profiles/<站>`). **该目录里存着登录会话, 等同登录凭据, 不要拷贝或分享.** 已用 `firefox_user_prefs` 关掉保存密码与表单自动填充 (`BROWSER_PREFS`); 取回的 cookie 排除 Cloudflare 自家的 (`cf_*`、`__cf*`、`_cf*`); 用户自己关窗时退出上下文抛的 `TargetClosedError` 不会盖掉 `window_closed`; Playwright 错误的首行经 `secret_scrub` 只写进 debug 日志. 表单里有要用户自己做的验证项 (`LoginForm.human_check_selector`; JavLibrary 是「视觉验证」下拉框 `#verification`, 按图选物件) 时, 程序只填账号密码并把焦点移到验证项上, 不点登录按钮: 空着提交站点会弹「请选择」的提示, 用户得先关掉. 选好后由用户自己点「登入」, 之后照常按 `success_cookie_names` 判成功.


## 加入下载的「我想要」写入

「加入下载」(见 [downloads.md](downloads.md)) 同时把片写进账号的「我想要」: 任务 `JAVLIBRARY_WANT` (`javlibrary_sync/want.py`), 与 `JAVLIBRARY_SYNC` 互斥 (同一账号一次一个写入者, 不受同步总开关限制). 每部片先在站内检索 (账本里已有站内编号则直接取详情页), 写前核对页面番号与请求番号是同一部 (`is_same_number`), 页面本来就是「我想要」的记 `preexisting` 不写, 写完按需重开详情页核对. 取消下载、入库后撤想要 (不论是不是用户原本标的) 也走这条路径. 状态机 `download_requests.jl_state`: `pending_add` / `writing` (租约; 进入时记写入意图 `jl_intent`: 加 / 撤, 加的写请求发出前再记 `add_sent`; 进程中断或任务被取消遗留的按意图恢复: 撤回 `pending_remove`, 加且已发出的回 `pending_add` 并标 `add_resume`, 重写时页面已想要算我们写的、取消下载要撤) / `added` / `preexisting` / `pending_remove` / `removed` / `not_on_site` (进行中的请求隔 7 天复查) / `failed`. 站点级停止 (登录失效、被拦、预算用完、过盾不可用) 不计单部失败, 30 分钟后再来; 单部失败按 1 小时、6 小时、24 小时退避, 连续 5 次记 `failed`. 写入中途被取消 / 重新加入时, 写完按「当时的请求状态」改判. 测试模式开着时, 前端在「加入 / 取消下载」前先确认 (写外部账号不进测试模式记账), 任务结果与日志标注测试模式.
