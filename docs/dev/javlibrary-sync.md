# JavLibrary 状态同步

(fork) 读 JavLibrary 账号的「已拥有」「看过了」「我想要」, 与本地对出差异, 只按用户的决定写账号. 总开关 `javlibrary_sync.enabled` 默认关. 写接口的 `type` 对应关系 (`javlibrary_sync/gateway.py::FAVORITE_TYPE`) 12-15 已按站点影片页脚本 `js/videocensored.min.js` 静态核对: 看过 1、拥有 2、想要 3 (与页面上按钮的排列顺序不同; 之前按顺序推断的 想要 1 / 看过 2 / 拥有 3 全错), 请求体 `type=<type>&targetid=$ajaxid`, 应答 JSON 里 `ERROR` 大于 0 算成功 (`write_succeeded`). 应答可能被浏览器渲染成 `<pre>{json}</pre>` 或 `<html><head></head><body>{json}</body></html>` 的外壳, `write_error_code` 剥掉标签、还原 HTML 实体后取 JSON 对象 (整体必须是一个对象); `ERROR` 为非正数记「站点拒绝」(`site_error_<值>`, 日志里附可读说明 `describe_write_error`). 站点脚本对收藏写接口只分 `ERROR > 0` 成功与其余出错, 脚本里没有 -1 = 未登录的分支 (提示文字在站点语言文件里, 本机取不到, 未核实), 所以 -1 仍按单部失败处理 (连续 5 部即停), 不当作登录失效. 12-15 已对真实账号核对 (SSIS-961, 原本想要 / 看过 / 拥有都没标; 用户同意): 经 clearance 直连加「我想要」应答 `{"ERROR":1,"ID":...}`, 再读详情页为已想要; 撤掉应答 `{"ERROR":1,"DATA":1}`, 再读复原. 所以硬闸 `FAVORITE_TYPE_VERIFIED` 已改为真. 硬闸为假时 (以后若要临时关写入) 任务照常读三份清单、存账号快照与想要清单, 但拒绝写入 (停止原因 `params_unverified`, 不算失败), `HttpGateway.write` 自己也拒绝, 界面开关禁用. 同一次核对里改前的写法 (经 solver、cookie 被丢) 得到 `ERROR -1`, 可见 -1 至少包括未登录的情况; 仍按单部失败处理 (连续 5 部即停).

## 本地三种状态 (用户 12-28)

| 状态 | 本地口径 |
|------|----------|
| 拥有 | 有在库视频, 或有资料且 115 上有云端数据 (视频或压缩包; 手动认领成「不是影片」的不算). 只有资料不算拥有. 115 上的番号只多了门店码或补零写法不同 (`24VDD-177` 对 `VDD-177`, `AV-066` 对 `AV-66`) 时按同一部认, 那个写法本身是片库另一部片的除外. 弃置包与账本记录只是辅助信息 (差异列表里的标注), 不参与判定 |
| 看过 | `watch_marks` 里任一来源: Emby 有观看记录 (看完或中途停下), 或用户选了把账号的「看过了」同步到本地 |
| 想要 | 下载列表里进行中的请求 (片库的「想要」按钮与「加入下载」是同一个清单, 见 [downloads.md](downloads.md)) |

## 差异与决定

账号与本地不一致的列成差异 (`javlibrary_sync/diffs.py` 分类, `review.py` 对比与执行决定), **不按规则自动写**. 账号那一侧是最后一次完整读完三份清单时的快照 (`javlibrary_remote`); 还没读过时没有差异可比.

| 类别 | 可选动作 |
|------|----------|
| `owned_local_only` 本地拥有、账号没标 | 写账号 / 忽略 |
| `owned_cloud_only` 账号拥有、本地没有 | 撤账号的拥有 (`to_cloud`) / 加进本地想要并预先刮削, 账号不动 (`want`) / 跳过 (`ignore`) |
| `watched_local_only` | 账号标看过 / 清掉本地的看过 (只限账号同步来的; 本地的看过来自 Emby 时没有这一项, 随 Emby 变) / 忽略 |
| `watched_cloud_only` | 记到本地 (`javlibrary` 来源, 不写 Emby) / 撤账号的看过 / 忽略 |
| `wanted_cloud_only` | 加进本地想要 (账号不重写) / 撤账号的想要 / 忽略 |
| `wanted_local_only` | 写账号 / 本地取消 / 忽略 |
| `wanted_cloud_owned` 账号想要、本地已拥有 (没有进行中的请求) | 撤账号的想要并加账号的拥有 / 忽略 |

- 「全部 + 同步到账号」不带上 `owned_cloud_only`: 撤账号的「已拥有」要在三选一里选, 或逐条 / 整类明确选. 界面上这个组合点了先弹确认框, 写明账号上将加、撤几部 (接口 `/javlibrary-sync/diffs` 的 `sync_all`, `review.sync_all_writes`); 批量「账号同步到本地」(本类全部 / 全部) 和「账号拥有」三选一 (没有默认项) 也先确认, 按类别列条数 (接口的 `actionable`).
- `jl_state` 为 `not_on_site` 的请求不列进 `wanted_local_only` (站上没有, 永远对不上).
- 决定记在 `javlibrary_decisions`, 同一次提交一个 `batch_id`. 本地动作当场做; 「已拥有」「看过了」的账号写入记 `pending`, 由 `JAVLIBRARY_SYNC` 执行; 「想要」的账号写入走 `JAVLIBRARY_WANT` 的单部状态机.
- 同一部同一种写入批准了多次 (落在两类里、重复提交) 只写一次, 决定一起记结果. 开跑时核对一次, 写每一部前 (等待之后) 重读决定是否已取消、按番号重算本地拥有 / 看过, 每次写请求前再看一次决定是否还在; 待执行区块把同一种写入的几条合成一行, 一起取消. 同步任务在跑时 `/status` 不算差异条数 (`diff_total` 为空).
- 执行前按刚读到的账号现状和本地现状再核对: 账号已是目标记 `done` (`already`), 本地情况变了记 `failed` (`local_changed`), 不写. 单部失败记 `failed`, 差异重新列出; 预算用完或站点级停止时保持 `pending`.
- 忽略 / 跳过的不再列出 (可勾「显示忽略过的」). 决定历史按影片 / 批次 / 天查看和清除: 清掉后下次再问, 清掉待执行的等于取消 (写请求真正发出前都拦得住); 清掉时请求已经发出的, 结果补记回历史 (写成记 `done` / `cancel_too_late`); 已经做过的动作不回退.
- `javlibrary_sync.include_deleted` 已停用: 删掉的片和别的片一样, 作为差异由用户决定. 删除归档只当辅助信息标注.

「我想要」清单另存一份 (`javlibrary_wanted`, 记首次看到时间), 只在三份清单都读完后对账.

## 看过: 读 Emby

`javlibrary_sync/emby_watched.py`, 只发 GET: 用户列表, 再按用户分页读影片条目的路径与播放数据. 多个用户取并集. 番号按文件名识别, 认不出用上级文件夹名, 仍认不出的跳过并计数. 只有条目还在、播放记录没了才清掉 Emby 来源; 条目整个不在了 (删了视频、挪走) 保留原记录, `emby_seen_at` 是最后一次见到它的时间. 任何一步读不全就什么都不改. 每次同步任务读一次; 界面的「从 Emby 读播放记录」(`POST emby-watched`) 只做这一步, 不碰 JavLibrary, 不受总开关限制.

## 读与写

- 读: `mv_owned.php` / `mv_watched.php` / `mv_wanted.php`, 每页 20 条, 走 `HttpClient.get_html`, 翻页间隔 `list_interval_*`. 读不全 (该有条目的页解析出 0 条, 或读到的条数少于页首的清单总数) 整个任务停 (`page_unrecognized`): 不存快照、不对账、不执行决定. 清单页是登录页时停 (`login_lost`). JavLibrary 没声明 `login_cookie_names`, 登录熔断对它不一定生效 (不去猜 cookie 名), 可靠的提示只有任务结果里的「登录已失效, 请点登录」; `release_login` / `trip_login_circuit` 的调用保留, 无害.
- 写: `POST /ajax/ajax_cv_favoriteadd.php` / `ajax_cv_favoriteremove.php`, 表单 `type`、`targetid` (详情页脚本里的 `$ajaxid`). 站点有 Cloudflare, 必须经过滤服务. **带登录 cookie 的写请求由程序直连发** (12-15 协调者对真实账号写一次, 应答 `<html><head></head><body>{"ERROR":-1,"ID":""}</body></html>`, 账号没变; 用假 cookie 对公共回显站点实测, 12-15 实测经它发的写请求不带登录 cookie, 所以改成直连发; 读页面能带上登录态, 是因为 `get_page` 先走「复用 solver 的 cf_clearance 直连」, cookie 放在直连请求里). 因此 `SolverBackend.post_form` 带 cookie 时同样复用 clearance 直连 (curl_cffi, UA / TLS 指纹与 clearance 同族, 带 `X-Requested-With`、`Origin`、`Referer`): 没有 clearance 先让 solver 打开站点首页拿一个; 直连被拦 (403 / 503 / 挑战页) 作废后重新拿一次; 拿不到 (复用被关、熔断、过不了盾) 抛 `CRAWLER_UNAVAILABLE` (停止原因 `solver_unavailable`), 不会发出没有登录态的写请求. 不带 cookie 才用 `request.post` (不用会话). 服务端下发的 Set-Cookie 与读路径一致, 不回写会话. 12-15 已对真实账号验证通过 (见上), 入口 `HttpClient.post_form_via_solver` (返回前对非空正文跑 `classify_block`, 挑战页 / 封禁页抛 `SourceError`); 没配 `network.browser.solver_url` 报 `CRAWLER_UNAVAILABLE`.
- 请求预算与刮削共用 (每小时 / 每天的站点上限, 经 `web.acquire`); 预算用完停在当前位置, 下次接着做.
- 每部片写入前随机等 `interval_min_s`~`interval_max_s`, 同一部的两次写入间隔固定 3 秒. 一部片占一个主机独占段, 覆盖整部片 (取详情页和全部写入); 段内写入间隔会让同站的刮削等 6~12 秒, 这是站点要求写入紧跟自己打开的那一页. 连续 5 部失败即停 (只数 HTTP / 站点类错误; 「没找到」「站内编号取不到」「番号对不上」不计也不清零). 总开关每部片之间重读, 运行中被关掉就停 (`disabled`).

## ajaxid 的来源

按顺序取, 取到即写账本: 账本 -> `Metadata.raw.javlibrary.ajax_id` (爬虫解析详情页时顺手记, 不进聚合) -> 第一层 `sources.db` 页面观测关联的 `raw-pages.db` 详情页原文 (只取没被取代的快照) -> 网络 (已知站内编号开详情页, 否则按番号检索). 站点上找不到的片 7 天内不再搜. 「找不到」只认得出的结果页 (有列表容器、没有对得上的条目) 或番号对不上的详情页; 两种页面都不是 (出错页、改版) 记单部失败 `page_unrecognized`, 按失败退避重试, 不记成站上没有.

**番号核对**: 写接口只认 id, id 对错片会写到别人身上. 所以除检索结果外, 每个来源的 id 都要连同「取到它的详情页上显示的番号」(`#video_id` 下的 `.text`) 一起用 `is_same_number` 口径 (`codes.fold_key`, 与 `crawlers.parsing.fold_number` 一致) 核对: 账本存 `page_number`, 快照取 `raw.javlibrary.number` (片库视图 SQL 与 `facets.py` 一样过滤 `_stale` 与非 released 的 `_identity`), 留存页面与按站内编号开的详情页直接读页面番号. 对不上或缺失就丢弃 (计入 `ajax_discarded`, 账本里的旧 id 会被替换) 并改走检索.

**写后核对**: 每次运行第一部写完后重新打开详情页, 用 `DetailState` 核对对应按钮确实变了、番号也对, 不对停 (`write_unverified`); 核对前不记成「已写成」(第一部的后一个写入失败时, 前一个也先核对再记).

**先记后写**: 每个写请求发出前, 账本先记「准备写」的值 (`owned_pending` / `watched_pending`). 成功 (第一部要核对过) 后写进 `owned` / `watched` 并清掉; 站点明确没执行的失败 (`site_error_*`、408 以外的 4xx、没取到写接口 id、登录失效、401 / 403、被拦、预算用完等) 当场清掉. 超时、5xx、认不出的应答、任务取消、进程被杀时不知道写没写成, 记录留着, 下次读完三份清单先核实: 账号已是准备写的值就认作我们写的 (补进账本, 删片时能撤), 否则丢掉, 要写的照常重写. 账本只认有「准备写」记录的标记, 用户自己在站点上点的不会认成我们写的 (账本现在只是辅助记录, 不决定写什么). 限度: 不知道结果、写请求实际没生效, 而用户在下次同步前自己点了同一个标记时, 分不出来.

## 存储与任务

- 主库两张表 (迁移 `64785162b6ad`, 「准备写」两列在其后的迁移里加): `javlibrary_sync_entries` (账本: 番号、站内编号、ajaxid 与它的页面番号 `page_number`、我们最后写入的 owned / watched、准备写而结果未知的 `owned_pending` / `watched_pending`、删除批次确认 `delete_confirmed`、最后同步时间与错误类别; 不对 `metadata` 建外键) 与 `javlibrary_wanted`; 迁移 `a4d1c7e9b260` 加 `javlibrary_remote` (账号快照)、`javlibrary_remote_state` (读取时间)、`watch_marks`、`javlibrary_decisions`.
- 任务 `JAVLIBRARY_SYNC` (`handlers/javlibrary_sync.py`, 逻辑在 `javlibrary_sync/executor.py`), 并发 1. 定时由 `javlibrary_sync/auto.py` 按设置 `cron` 入队 (本机时间, 重启不补跑); 已有同类任务时不重复入队.
- 日志只写番号、动作、结果类别, 不写 cookie 与页面内容.

## 接口与界面

`/api/javlibrary-sync/`: `GET status`、`POST run` (关闭或已有任务返回 409)、`POST emby-watched`、`GET diffs`、`GET diffs.csv`、`POST decisions` (`items` / `category` / `all` 三选一)、`GET`/`DELETE decisions/history`、`GET wanted`. 决定与清历史归人工接口 (`api/human_only.py`). 「JavLibrary 同步」界面在「订阅源」页 (`routes/feeds.sources.tsx`) 的右侧抽屉 (`?panel=javlibrary`), 打开才挂载: 内容是 `web/src/components/javlibrary-sync/javlibrary-sync-panel.tsx`, 顶部放 `javlibrary-sync-card.tsx` (总开关在卡片里, 对应字段在通用表单中隐藏), 接着是差异列表 `diff-section.tsx` 与决定历史弹窗 `history-modal.tsx`, 下面用同一个 `SchemaForm` 渲染设置页登记表 (`settings-layout/layout.ts` 的 `javlibrary_sync` 页) 解析出的字段块, 保存走同一个 `PATCH /api/config`. 登记表里的 `javlibrary_sync` 页仍登记这些字段 (编译期覆盖检查不受影响) 但标 `hidden`: 设置侧栏与分页不显示.

面板只在任务运行时每 5 秒轮询状态, 否则 60 秒; `site_blocked` / `too_many_failures` / `write_unverified` 在面板上用醒目告警显示; 测试模式开着时提示「写入外部账号不进测试模式记账, 无法一键还原」(不拒绝运行).

## 登录窗口 (`net/login_window.py`)

站点设置里的「登录」用 camoufox 持久配置目录 (`browser-profiles/<站>`). **该目录里存着登录会话, 等同登录凭据, 不要拷贝或分享.** 已用 `firefox_user_prefs` 关掉保存密码与表单自动填充 (`BROWSER_PREFS`); 取回的 cookie 排除 Cloudflare 自家的 (`cf_*`、`__cf*`、`_cf*`); 用户自己关窗时退出上下文抛的 `TargetClosedError` 不会盖掉 `window_closed`; Playwright 错误的首行经 `secret_scrub` 只写进 debug 日志. 表单里有验证项 (`LoginForm.human_check_selector`; JavLibrary 是「视觉验证」下拉框 `#verification`, 按图选物件) 时, 程序只填账号密码并把焦点移到验证项上, 不点登录按钮: 空着提交站点会弹「请选择」的提示. 照常按 `success_cookie_names` 判成功.


## 加入下载的「我想要」写入

「加入下载」(见 [downloads.md](downloads.md)) 同时把片写进账号的「我想要」: 任务 `JAVLIBRARY_WANT` (`javlibrary_sync/want.py`), 与 `JAVLIBRARY_SYNC` 互斥 (同一账号一次一个写入者, 不受同步总开关限制). 每部片先在站内检索 (账本里已有站内编号则直接取详情页), 写前核对页面番号与请求番号是同一部 (`is_same_number`), 页面本来就是「我想要」的记 `preexisting` 不写, 写完按需重开详情页核对. 取消下载、入库后撤想要 (不论是不是用户原本标的) 也走这条路径. 状态机 `download_requests.jl_state`: `pending_add` / `writing` (租约; 进入时记写入意图 `jl_intent`: 加 / 撤, 加的写请求发出前再记 `add_sent`; 进程中断或任务被取消遗留的按意图恢复: 撤回 `pending_remove`, 加且已发出的回 `pending_add` 并标 `add_resume`, 重写时页面已想要算我们写的、取消下载要撤) / `added` / `preexisting` / `pending_remove` / `removed` / `not_on_site` (进行中的请求隔 7 天复查) / `failed`. 站点级停止 (登录失效、被拦、预算用完、过盾不可用) 不计单部失败, 30 分钟后再来; 单部失败按 1 小时、6 小时、24 小时退避, 连续 5 次记 `failed`. 写入中途被取消 / 重新加入时, 写完按「当时的请求状态」改判; 没写成 (失败、站点级停止、任务取消、进程重启) 退回待办时同样按当时的请求状态: 已结束的请求不再写想要 (写请求可能已发出的改排撤), 撤到一半又加入的改排加; 每个写请求发出前再核一次请求状态 (排进通道前一次; 渲染名额、限速、过盾都等完、真正发出前再一次). 加入 / 取消对请求行用条件写入, 期间状态变了就重读再算. 测试模式开着时, 前端在「加入 / 取消下载」前先确认 (写外部账号不进测试模式记账), 任务结果与日志标注测试模式.
