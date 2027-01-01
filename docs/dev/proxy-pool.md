# 代理池 (fork)

多个代理出口组成一个池, 站点按名字挑选出口; 被限速 (429) 或连不上的出口自动冷却并换下一个. **不配置 `network.proxy_exits` 时行为与旧版完全一致.** 代码在 `src/amane/net/proxy_pool.py` (路由与冷却)、`src/amane/crawlers/archive_pool.py` (存档门的多出口版)、`src/amane/api/routes/proxy_exits.py` (状态接口)、`src/amane/net/surfshark*.py` (Surfshark 节点), 上游文件只留 `(fork)` 接入点.

## 配置

- `network.proxy_exits: dict[名字, ProxyExit]`: `url` (带协议; 含密码, 按 `x-secret-bound-to` 随地址绑定, 改地址要走 rebind 确认)、`region` (`jp` / `other` / `unknown`)、`enabled`、`max_concurrency` (默认 8, 全部站点合计)、`egress_group` (公网 IP 相同的出口填同一组名: 冷却与限速合并计算; (fork, Q485) 留空 = 按代理地址 (主机 + 端口; 协议与账号密码不参与, 端口缺省按协议补默认; 端口写错时按原文归组) 归组: 同一地址起几个名字 (含全局代理、多账号站主账号的专用代理) 合并; 同地址的另一个出口显式填了组名则跟它走; 同一网关靠账号区分公网 IP 的要各填一个组名分开, 改了地址就是另一个出口). 名字限小写字母 / 数字 / `_` / `-`, `direct` 与 `global` 保留. 名字校验、账号站校验与 wayback 默认值的补缺在 `config/proxy_exits.py`, `ProxyExit` 本身在 `config/manager.py` (要继承 `SettingsModel`).
- 站点 `SiteConfig` 新增四个字段 (放在类末尾): `proxy_exits` (有序出口列表, 元素可写池里的名字、`direct`、`global`、`@pool`=池里全部可用出口; 留空 = 沿用 `use_proxy` / `proxy`)、`rate_limit_scope` (`site` / `exit`, `exit` = 每个出口各按站点限速算一份)、`sticky_exit`、`exit_region` (`any` / `jp` / `non_jp`; `direct` 与 `global` 地区未知, 选了 jp / non_jp 就不参与). 后三项在设置页只有该站配了 `proxy_exits` 时才显示 (`x-visible-when` 的 `non_empty` 写法).
- 账号站 (`config/proxy_exits.py::SITES_WITHOUT_EXIT_SCOPE`: `javdb` / `javlibrary`, 以及按 API key 限次的 stash-box 两站 `javstash` / `stashdb`): 构建时强制 `rate_limit_scope=site` 与 `sticky_exit=true` (登录态与按账号限速); 没写这一项时配置里取 `site`, 明写 `exit` 被校验拒绝. **一个账号固定一个出口**: `proxy_exits` 展开后多于一个时只用第一个 (`@pool` 即池里第一个, 记 warning `proxy exit account site single`), 出口断了只等或跳过, 不换 IP; 设置页的出口选择器对它们只能选一个、不提供「池里全部」(`x-single-keys`). 不报配置错误, 免得旧设置启动不了.
- **限速按谁算** (用户 12-30: 「如果不是要过盾，那就是每个接口分开来；如果要过盾或者是有账号的，那就是按照统一计算。」, 「接口」指出口): `rate_limit_scope` 默认 `exit` (配了多个出口时每个出口各按站点限速算一份). 账号站、要过盾的站 (`enums.CLEARANCE_SITES` = `javlibrary` / `javten` / `surugaya` / `xslist`, 与爬虫的 `needs_browser` 一致)、配了 cookie 或 `api_token` / `api_user` 的站固定整站一份, 设置页不显示这一项; 要过盾的站与配了 cookie / 密钥的站也不走默认出口.
- **同一 IP 一份节奏**: 不走出口路由的请求 (浏览器 / solver) 取限速许可时, 主机的计划按出口限速就按它实际走的出口归桶 (`ExitRouter.rendered_limiter`: 站点代理或账号出口; 都没有时本机浏览器按直连, 过盾服务按过盾复用代理、没设也按直连), 与同一出口组的直连是同一个桶; 不同出口互不影响. 账号层照旧另算 (非主账号按自己出口那一份). 过盾服务没指定代理、复用代理也留空时按设计从本机直出. 不按出口限速的主机整站一个桶.
- Surfshark 节点列表下载失败后 600 秒内沿用旧缓存 (`net/surfshark.py::LIST_RETRY_S`): 只是公开列表的重试间隔, 不是站点限速, 不做设置项.
- `network.default_exits` (无账号站默认出口, 写法同站点的 `proxy_exits`, 默认空 = 不启用): 站点**没配自己的出口、原本走全局代理 (`use_proxy` 开、没填 `proxy`)、没配 cookie、没填 `api_token` / `api_user`** (限额按账号算, 换 IP 不会多), 且不是账号站、不是要过盾的站时, 改走这些出口, `rate_limit_scope=exit`、非粘性 (每个出口各一份站点限速, 请求交给在途最少的出口). 站点的 `exit_region` 照样过滤. 一个 host 只要被不适用的站点用到 (配了 cookie / API key / 专用代理 / 直连 / 自己的出口 / 账号站 / 要过盾的站), 就不给它加默认出口, 免得带 cookie 的请求换了 IP. 要日本 IP 的站 (DMM 等) 也会走默认出口, 只填与全局代理同地区的出口.
- **几个站共用一个主机时的限速** (`net/http.HostPace.merged`, 整站限速器与出口计划同一条规则, 与站点顺序无关): 速率取设过 `rate_limit` 的站里最慢的, 抖动跟那个站, 并发取设过的最小正数; 都没设速率时用 `network.default_rate_limit`.
- **seesaawiki.jp 走直连加默认出口** (`proxy_pool.DIRECT_AND_DEFAULT_SITES`: `sougouwiki` / `sougouwiki_film` / `avwiki_perfect` 共用这个主机): 设了 `network.default_exits`, 且这三个站都没配自己的出口、专用代理、cookie 时, 主机的出口是直连 (排第一) 加默认出口, `rate_limit_scope=exit`、非粘性, 不看各站的 `use_proxy`. 站点限定了 `exit_region` 时出口要同时符合. 过滤后除直连外没有出口、或别的不适用默认出口的站也用这个主机时, 按上一条处理. 用户自己给三站之一配了多个出口、按出口限速 (`rate_limit_scope=exit`) 且不固定出口时, 这个主机同样按 IP 并行. 名单同步的 NHpedia 固定走直连 ([performer-flag.md](performer-flag.md)).
- `wayback_dmm` / `wayback_official` / `wayback_mgstage` 默认 `proxy_exits=["direct", "@pool"]`、`rate_limit_scope="exit"`: 多一个不经代理的独立 IP. **池里没有任何启用的出口时不建路由 (`from_config` 返回 `None`), 全部走旧路径**, 即不配置 `proxy_exits` 时行为与旧版完全一致.
- 浏览器渲染与 solver 不走出口池, 仍按 `network.proxy` / 站点 `proxy`; 配了多个账号的站例外, 走主账号现在的出口.

## 限速的层次

一个站可能同时受几层限制, 请求要同时满足每一层, 实际频率取最紧的那层. 按 IP 限速的站多几个 IP 能变快, 按账号或 API key 限额的站换 IP 不会多.

| 类别 | 账号 / 密钥 | 每个 IP | 整站合计 | 依据 |
| --- | --- | --- | --- | --- |
| 账号站 (`javdb` / `javlibrary`) | 按账号: 一个账号一个固定出口、一份限速与请求预算 (见「多账号」) | 随账号的出口 | 未核实 | 登录态绑定 IP |
| stash-box (`javstash` / `stashdb`) | 按 API key, 每分钟 60 次 | 不分 | 就是密钥那一份 | 站点公布的限额 |
| 填了 `api_token` / `api_user` 的其他站 | 按账号: 走全局代理一个出口、整站一份限速 | 不分 | 就是站点限速那一份 | 限额数值未核实 |
| `www.minnano-av.com` (`minnano` / `minnano_film`) | 无 | 间隔至少 6 秒 | 不用节点: 各默认出口各算; 用节点: 最多单个 IP 的 4 倍 (与设置 `total_multiple` 取小, 不低于原线路出口数) | 一个 IP 约 6 秒一次、一天约 3,200 次没有被拦; 两个出口同时出过一次人机验证. 整站是否另有合计上限未核实, 4 倍是本项目取的值 |
| `seesaawiki.jp` (`sougouwiki` / `sougouwiki_film` / `avwiki_perfect`) | 无 | 间隔至少 5 秒, 同时最多 1 个 | 直连加默认出口各算; 拦机房 IP, 不用节点 | 一个 IP 5 秒一次、一天约 5,400 次没有被拦. 整站合计上限未核实 |
| 其他没有账号的站 | 无 | 站点限速 (配了多个出口时每个出口一份) | 使用节点时最多单个 IP 的 `total_multiple` 倍; 其余没有单独的合计 | 站点各自的设置 |

- 按主机的层次写在 `net/proxy_pool.py::HOST_LIMITS` (`HostLimits`): 每个 IP 的最小间隔、是否单在途、节点合计倍数、几个 IP 接连受限时是否整站停、有哪些来源. `EXIT_PACED_HOSTS` 与 `EXIT_SINGLE_FLIGHT_HOSTS` 由它得出. 没有登记的主机只按站点设置.
- **几个 IP 接连受限就整站停** (`pause_all` 的主机, 有没有节点都一样): 10 分钟内 2 个及以上出口组收到 429 或人机验证 (同一出口组多次只算一个), 视为整站限速: `ExitHealth.pause_host` (有 `Retry-After` 用它, 否则走 `PAUSE_LADDER`), 这一次不换出口、不换节点, 记 `site paused` (`reason=several_ips_limited`). 暂停期内任何出口、浏览器与 solver 都不请求这个主机, 到期自动恢复; 主机门不另外冷却, 进门前、轮到自己时和发出前各查一次, 排队中的请求直接以 `exits_cooling` 失败. 账号站、粘性计划与钉住出口的请求不计.
- **不计入整站停的**: Surfshark 节点在这个网站上还没成功过就被质询 (多半是这个 IP 信誉差, 只停用该节点; 429 照计); 普通 403 (不用节点时另有换出口核对, 使用节点的网站按节点停用与换节点上限处理, 见「Surfshark 节点」); 来源从 200 正文认出的拦截页.
- **图片回 403** (网址路径以图片扩展名结尾, 只对登记了层次的主机): minnano 的头像与页面同主机, 缺图也回 403, 不停用节点、不冷却出口、不计入任何拦截次数, 也不换 TLS 指纹; 经节点取到的回原线路再取一次, 仍 403 就照缺图处理.
- 整站暂停期间, 只请求这些来源的刮削任务留在队列里; 已经在跑的演员单站任务放回队列, 不算失败 (同来源被失败暂停), 按剩下的暂停时间再认领.

## 路由与冷却

- `ExitRouter.begin(host)` 取出该 host 的出口计划 (`SitePlan`) 并选出口: 粘性站点固定首选 (只有它在该 host 上不可达才换); 非粘性按「在途数最少」选 (`EXIT_PACED_HOSTS` 里的主机先选最早轮到的 IP; `EXIT_SINGLE_FLIGHT_HOSTS` 里的先避开正有请求的 IP). `WebClient._send` 在发送前后调用 `begin` / `permit` / `ok` / `failed` / `release`; 换出口由 `failed` 的返回值 (是否应换) 驱动, `_send` 自己重发, 不占重试预算, 最多换 `min(出口数 - 1, 3)` 次.
- `ExitHealth` 跨热重载重建共享 (挂在 `AppRuntime.exit_health`, `build_network_stack(exit_health=)` 传入); `from_config` 把当前在用的出口集合交给它 (`retain`), 改地址 / 删除的出口的状态行与记录随之消失.
- **429 冷却**按 (出口组, host) 记: 响应带 `Retry-After` 就直接取用 (封顶 1 小时), 否则按连续次数走 30 / 60 / 120 / 300 / 600 秒阶梯; 成功一次清零连续计数. **只有非粘性站点在 429 时立刻换下一个出口** (存档来源经存档门池也会换); 粘性站点只冷却, 沿用原重试路径, 下次 `begin` 会等冷却结束.
- **不可达**按 (出口, host) 记 (60 秒, 连续再失败 300 秒), 条件: curl 码 5 / 7 / 97, 或 28 且消息是「Connection timed out」(连代理超时); 经代理的隧道超时 (如 `CONNECT aborted`) 是目标站的事, 不算. **直连永远不标记, 计划里只有一个出口时也不标记** (保持原来的重试次数). 钉住出口的请求遵守同样规则, 只标记不换. 可标记时粘性站点也换出口.
- 全部出口冷却时: 最早恢复不超过 30 秒就等, 否则抛 `ExitsUnavailable` (`net/exit_errors.py`, `RequestError` 子类) 429 `exits_cooling`; 全部不可达抛 CURL 类 `exits_down`. `WebClient._send` 只对 `ExitsUnavailable` 原样上抛, 其它 `RequestError` 照旧处理.
- 调用方把 429 放进 `fail_fast_statuses` (存档来源) 或请求被 `pin_exit` 钉住时, `WebClient` 不冷却也不换出口 (由调用方的门处理, 避免双重计数); 单出口的存档仍走旧 `ArchiveGate`, 行为不变.
- **Cloudflare 质询** (`cf-mitigated: challenge` 头, 或质询状态码加质询页正文, 判定同 `_is_cloudflare_challenge`): 计划里不止一个出口且非粘性时, 该出口组在这个 host 上暂停 1 / 2 / 4 小时 (`BLOCK_LADDER`, 连续再遇到升档, 冷却记录与 429 共用, 状态说明写 `challenge @ host`), 立即换出口重发; 调用方要求质询立即失败 (`challenge_fails_fast`, 转浏览器) 时也先换完出口再交回. 粘性站点 (账号站、登录态) 与单出口不暂停, 照原路径交给浏览器 / solver. 没有质询特征的 403 按下两条处理.
- **站点拒绝熔断** (`ExitHealth.reject`): 非粘性、未钉住、计划里不止一个出口时, 某出口组在 host 上连续被拒 (403 / 406, 没有质询特征; 换指纹试探中的质询不算) 达到 `REJECT_THRESHOLD` (3) 次, 且别的出口组在这个 host 上成功过、现在也可用, 就按 `REJECT_LADDER` (10 / 30 / 60 分钟, 再被拒升档) 暂停该出口组 × host 并换出口重发, 记 INFO `proxy exit rejected` (站、出口名、连续次数、暂停秒数、恢复时刻); 成功一次清零连续计数. 状态只在内存, 重启清空. 没到暂停条件时走下一条的核对. 冷却记录与 429、质询共用, 状态说明写 `rejected @ host`.
- **换出口核对** (条件同上一条; 使用 Surfshark 节点的主机不做, `ExitRouter.rechecks`): 403 / 406 还没到熔断条件、且别的出口组现在可用时, 用同一网址在别的出口组重发一次 (每个请求最多一次, 不占重试预算, 受换出口次数上限约束). 重发成功, 或回了 404 / 410, 说明只有原出口被拒: 原出口组 × host 按 `BLOCK_LADDER` (1 / 2 / 4 小时) 暂停, 记 INFO `proxy exit rejected` (带 `confirmed_by`); 正在短档暂停的延长到这一档, 连续被拒的计数清零. 重发也是 403 / 406: 与出口无关, 不暂停, `RECHECK_QUIET_S` (30 分钟) 内该 host 不再核对 (期间有成功也不解除), 这个请求换指纹重发再被拒也不计数. 其他结果 (429、质询、5xx、连不上、别的 4xx), 或两次用的指纹不同 (别的请求中途换了指纹), 不下结论. 已按核对结果暂停的出口再回 403 只换出口, 不计数、不升档.
- 限速器按 `rate_limit_scope=exit` 以 (主机, 出口组) 为键; `rate_limit_scope=site` 仍以主机为键.

## 多账号

`javdb` (`account_keys.py::SITES_WITH_ACCOUNTS`) 可以配不止一个账号, 分担请求. 站点本身的 cookie / 登录 / 出口是主账号, `SiteConfig.accounts` 里的每一项 (`SiteAccount`) 是另一个账号: 自己的 `cookie`、`login_username` / `login_password`、一个固定出口 (`exits`, 默认直连) 和可选的 `hourly_limit` / `daily_limit` (留空跟站点设置). 会话键是站名 (主账号) 或 `<站名>@<账号名>`, 会话、连接记录、告警、浏览器资料目录都按它分.

- **一次刮削一个账号**: `Crawler.fetch` / `fetch_pinned` 与演员来源的取数经 `net/site_accounts.py::run_with_account` 选一个账号, 绑定在 `site_session.bound_session` (ContextVar) 上, 整次刮削的 cookie、出口、限速、请求预算与登录熔断都用它. 没绑定的请求用主账号. 没有其他可用账号时整段跳过, 行为与单账号相同.
- **选账号**: 依次比较「现在能不能用」(停用、登录熔断、预算用完、出口在冷却的靠后)、出口还要等多久、正在用它的刮削数、上次用它的时间. 配了其他账号后, 没有登录 cookie 的账号不参与. 刮削失败且原因是这个账号或它的出口暂时不能用、还有别的账号能用时, 换一个从头再来一次; 掉登录不换, 免得把同一个问题带给别的账号.
- **出口**: `SitePlan.accounts` 记每个账号的出口. 绑定了账号的请求只走它自己的出口, 429、连不上、连续 3 个不同网址回 403 或人机验证只记下这个出口暂时不能用, 不换出口 (同一个网址反复 403 可能是那一页不给看, 不算). 站点下发的 cookie 不进连接共用的 cookie 罐, 只由各账号的会话记. 主账号的限速器仍是整站那一份 (与浏览器渲染共用), 其他账号按 (主机, 出口组) 各一份; 两个账号选了同一个出口就共用一份. 图床不分账号, 走原来的线路.
- **浏览器渲染只给主账号**: 浏览器与 solver 走主账号现在的出口 (站点代理可能正是别的账号的出口, 不能照用), 其他账号的登录态不能从那个 IP 发出. 主账号的出口是直连而设了过盾复用代理时不渲染: 不给代理的过盾请求会走复用代理. 不用 bsk: 它是用户自己的浏览器, 不听代理设置. 其他账号遇到人机验证时停用它的出口 (`BLOCK_LADDER`), 由别的账号接手; 主账号的人机验证没过时也换别的账号, 并歇 `CHALLENGE_REST_S` 再分到刮削.
- **改设置时**: 删掉或停用的账号, 已经绑定它的刮削仍用它自己的 cookie 与出口做完, 不会退回主账号的 cookie. 停用的账号再启用时接着用原来的会话, 删掉后同名重建从头算. 给账号换了出口后, 旧网络栈上的刮削不再为它发请求, 已经在限速桶前排队的也不发 (新 cookie 不能从旧出口发出), 换别的账号重来.
- **界面**: 「账号与密钥」页主账号那一行里添加, 每个账号自己占一行 (登录、导入 Cookie、测试、修改、删除), 停用的标「未启用」. `/api/config/sites/{site}/` 下的 cookie、登录窗口与熔断接口用查询参数 `account` 指定账号, 不给是主账号. 配了其他账号时登录窗口走这个账号刮削用的出口 (`proxy_pool.login_exit`).
- 删除一个账号 (或代理池的一个出口) 时, 补丁里给这一条明确的 `null`: `dict[str, 模型]` 按键合并, 只是省略的条目会保留 (`config/manager.py::_deep_merge`, 前端 `markRemovedEntries`).

## Surfshark 节点

`network.surfshark` 让不登录的网站 (`sites`, 可选范围是 `config/proxy_exits.py::NodeSite`, 默认只有 `av_league`) 在原线路之外再使用几个 Surfshark 节点. 节点由 `net/surfshark_exits.py::NodeExitRouter` 追加在站点原有的出口之后, 不进 `network.proxy_exits`, `@pool` 与出口选择器里都没有它.

- **分工**: `net/surfshark.py` 取服务器列表并挑选节点 (非官方文档的接口, 无需登录; 缓存一天, 取不到时沿用旧缓存), 不依赖代理池, 115 的专用线路用同一份 (`node_catalog`); `net/mihomo_exits.py` 用一个 mihomo 进程给每个节点开一个本机端口, 逐个确认能连接、公网 IP 互不相同; `net/surfshark_line.py::NodeLine` 管连接的起停与节点的好坏; `net/surfshark_exits.py` 把节点接到路由上. 启停 mihomo 的 `net/mihomo_line.py` 与 115 共用.
- **起停**: `NodeLine` 是会话级的, 挂在 `ExitHealth.extra("surfshark", ...)`, 只由主进程在 `app/bootstrap.py` 登记; 重算子进程没有登记, 因而始终使用原线路. 首个请求只触发后台连接, 本身仍使用原线路 (成批补抓的请求, 以及原线路都在冷却或刚被拒绝过时, 等节点连接完成); `idle_minutes` 内没有请求就断开. 只连接 `node_count` 个. 连接失败 10 分钟后再试 (停用的节点先到期就到期时再试), 期间告警 `surfshark_unavailable`. 单个节点接不通时停用 `DEAD_S`, 以前能用的只停 10 分钟.
- **密钥与程序**: 私钥 `private_key` 按机密项存储, 与 115 专用线路共用; mihomo 由 `net/mihomo_program.py` 下载; 设置里只存节点短名, 节点地址与公钥使用时从列表取. 同一把密钥可以同时连接不同节点; 程序不让它同时使用同一个节点: 115 专用线路的节点自动排除, 别的程序用同一把密钥时, 它在用的节点必须填进 `skip_nodes`, 或填写它的查询地址 (`in_use_urls`), 由 `net/nodes_in_use.py` 读出: 挑选节点时与使用期间都会读取, 使用中的节点被别的程序选中时立刻换掉; 读不到时视为没有使用.
- **访问频率**: 每个 IP 沿用站点自己的限速; 整站另有一个合计限速, 是单个 IP 的 `total_multiple` 倍 (原有出口数更多时取原有出口数). `HOST_LIMITS` 里的主机 (minnano): 单个 IP 的频率取站点设置与最小间隔中较慢的, 倍数再与表里的取小, 主机门放行的 IP 数不超过这个倍数, 原线路与节点都按出口各算间隔, 分配请求时先选最早轮到的 IP. 每小时、每天的次数上限按整站计算. 来源自己的主机门 (`crawlers/host_gate.py`) 改为按 `ExitRouter.lanes` 个 IP (不含冷却中的) 放行, 否则各个 IP 只能轮流请求; 被限速后主机门不冷却 (`cool_host`), 各个 IP 的休息与整站暂停都由路由安排. 同时查询的演员数等于 IP 数 (`host_gate.py::one_visit`), 一位查完再开始下一位: 请求分散到所有排队的演员时, 中途暂停会使整批作废. 演员重试每轮的数量随倍数放大 (`handlers/actor_retry.py::round_scale`), 否则排队的请求不足以用满节点; 整站暂停期间不排 (`ExitHealth.paused_sites`).
- **被拦时**: 只停用被拦的那个 IP, 其余照常. 来源从正文认出的质询页同样只让那个出口休息 (`net/original_route.py::rest_challenged_exit`), 没有别的 IP 可用时才冷却主机门. 原线路 429 或连续 403 (按 `BLOCK_LADDER`) 冷却那个出口; 节点 429 就换一个, 到时间后可以再选 (`Retry-After` 优先, 否则按 `NODE_REST_LADDER`, 取到内容后从头算); 403 与人机验证使该节点停用 `BARRED_S`, 已通过试用 (前 3 次) 的只停 `PROVEN_BARRED_S` 再重新试用, 都不换指纹. 整站暂停 (`ExitHealth.pause_host`) 有两种情况: 没有 IP 可用也没有节点可换时暂停到最早恢复的一个, 原线路的出口都遇到人机验证时暂停 1 小时; minnano 另有「几个 IP 接连受限」一种 (见「限速的层次」), 原线路有两个及以上出口组时第二个被质询就先触发它, 按 `PAUSE_LADDER` 暂停, 「暂停 1 小时」那条只在原线路只有一个出口组或两次相隔超过窗口时生效. 同一个请求重发时只使用原线路. 钉住出口的存档请求经原线路收到 429 时整站暂停, 收到 403 不处理: 那是网页自己的限制. 质询页要到解析时才认得出的站点 (AV-LEAGUE) 由来源调用 `net/original_route.py::challenged_on_node` 处理; 经节点取到的页面只要认不出就按质询处理, 不得当成「站内没有」. minnano 的两个来源经 `get_minnano_page` 取页: 认不出 (没有站名与页面结构标记) 且来自节点时停用节点、回原线路重取, 仍认不出就抛 `empty_response` (不记「没有」; 重试受次数上限约束, 不像 `rate_limited`). 接连两个不同网址在原线路上都认不出 (中间没有正常页面) 才冷却主机门. 影片兜底的作品页认不出时用女优页列表上的信息.
- **网络错误**: 同一节点连续 3 次即视为断线: 从没通过试用的节点 6 小时内不再选它, 通过过试用 (前 3 次) 的只停 10 分钟.
- **换节点**: 正在访问的网站可用的节点不足 `node_count` 时, `NodeLine` 隔 `SWAP_S` 重连一次, 留下能用的, 其余换掉; 一个能用的都没有时提前到 `EMPTY_SWAP_S`, 期间原线路也不能使用的请求等新节点. 重连会断开全部节点, 因此先停止分配并等正在进行的请求结束. 挑选的顺序: 用户指定的、上次能用的、其余节点里最近 `FAULT_DAYS` 天不好用 (被拦、被限速、连接不上、断线) 次数少的. 这些记录与试用是否通过保存在 `<data_dir>/surfshark/nodes.json`, 重启后仍然有效. 次数上限 `max_barred` 默认为 0, 即不限制 (用户要求), 直到补足或列表里的节点都试过. 换节点不改变整站合计限速. 因几个 IP 接连受限而整站暂停期间不为这个站换节点 (`NodeLine.hold`).
- **换节点上限** (`HostLimits.max_new_blocked`, 只有 minnano 设了 6): 接连 6 个没成功过的节点第一次请求就被拦 (人机验证或 403), `NO_NEW_S` (24 小时) 内这个网站只用原线路和成功过的节点, 不为它换节点, 记 `surfshark new nodes stopped`; 中间有任何新节点成功就从头数. 只在内存, 重启清零. av_league 与存档不限.
- 挑节点时先只挑现在需要节点的网站都没停用的 (用户指定的 `nodes` 也一样), 不够 `node_count` 个时再用只被一部分网站停用的补足: 一个网站拦下的节点别的网站照样能用.
- `net/original_route.py` 独立成模块是为了避免循环导入: 来源代码不能导入 `surfshark_exits` (经 `mihomo_line` 会绕回配置).
- `NodeSite` 有 `av_league`、`archive` (网页存档的三个来源) 与 `minnano` (`minnano` / `minnano_film`); 用途是不需要登录账户的任务 (用户 12-22).

## 限速桶

限速在项目层面按 (站点, 账号, 出口) 各算一份, 跨任务共享, 保存设置重建网络栈时也沿用同一份 (`net/limiter_book.py`): 账号站一个账号一个出口, 就是一份 (javdb 默认 10~30 秒一次、每小时 240、每天不限); 无账号站配了多个出口 (自己的 `proxy_exits` 加 `rate_limit_scope=exit`, 或 `network.default_exits`) 就每个出口一份. 任务层不再为限速占着工作位: 请求全在桶前排队满 3 秒的任务让出工作位 (见 [task-system.md](task-system.md)「工作位软让位」), 桶前按任务优先级放行 (`concurrency/priority.py`).

`net/bucket_stats.py` 的 `BucketStats` 只做观测: `WebClient._send` 在选好出口后 `enter_wait(主机, 出口标签)`, 拿到许可时 `exit_wait` + `sent`, 中途失败 / 取消时 `exit_wait`. 出口标签: 池内是出口名, 池外是 `direct` / `site` / `global`. 发出数按分钟存最近 24 小时. 它挂在 `ExitHealth.extra("bucket_stats", ...)` 上 (会话级, 跨热重载保留, 重启清零), `build_network_stack` 传给 `WebClient(bucket_stats=)`. 存档门与主机门在 `WebClient` 之外的排队不计入.

## 存档门

`ArchiveGatePool` (`crawlers/archive_pool.py`) 在存档来源配了多于一个出口时替代单个 `ArchiveGate`: 每个 (出口组, 主机) 一个子门 (串行 + 最小间隔 4 秒; `GATE_PER_HOST=True`, 所以同一个 IP 对 `archive.org` 与 `web.archive.org` 的总频率最多是原来的 2 倍). 429 冷却 30 / 60 / 120 秒阶梯 (`Retry-After` 优先)、封顶 600 秒, 最多换 3 个出口; 钉住出口的请求没拿到 HTTP 回应 (出口连不上、TLS 被对端中途断开、超时等网络错误) 也换下一个出口重试 (同样共用 3 个出口的上限; 直连被 429 后换到的出口又断开时, 第三个出口照样有机会), 拿到的非 429 HTTP 错误 (5xx 等) 不换. 全部冷却且最早恢复超过 60 秒时按旧口径抛 `RATE_LIMITED` (`detail="cooldown"`). 放门时先同步更新占用与时间, 再用 `shield` 通知等待者, 在此处被取消也不会留下占用的子门. 门池经 `ExitHealth.extra("archive_gates", ...)` 挂在 health 上, 跨重建共享. 无路由 (测试桩) 或单出口走旧门.

剧照兜底 (`media/archive_still.py`) 遇到限速不立刻放弃: 预算内等最早恢复的出口 (`recovery_wait`) 再试, 单次最多等 60 秒 (`ARCHIVE_WAIT_MAX`, 等待记进排队时间钟, 不占总时限), 等不起才停; 同时兜底的片数等于存档主机的出口数, 没下完的在 `wayback_stills` 站点缺口里记下 (来源追溯的站点缺口可手动补抓).

## 主机门

`crawlers/host_gate.paced` 给各站点按主机限速 (同一出站通道上同一主机共用一个 `ArchiveGate`, 跨任务共享): 默认串行, 相邻请求在上一次结束后至少隔 `interval` 秒. 等门的时间记进取回的排队时间 (`QueueClock`), 不计入取回用时.

`proxy_pool.EXIT_PACED_HOSTS` 里的主机 (来自 `HOST_LIMITS`: minnano 6 秒, seesaawiki.jp 5 秒) 按出口各算间隔: 没有账号的站按 IP 限速, 几个出口能用就几个请求同时进行 (`ExitRouter.lanes`), 每个 IP 相邻两次发出至少隔这么久 (各出口自己的限速桶保证), 从发出时刻算. 出口冷却或不可达时名额随之减少, 只剩一个出口就是整站按这个间隔一次.

`SLOT_PACED_HOSTS` 里的主机 (现为 seesaawiki.jp) 按「发出时刻」限速: 响应回来不影响下一次的发出时刻. 只有一个 IP 时相邻两次发出至少隔 5 秒, 同时在途最多 1 个 (`SLOT_MAX_IN_FLIGHT`). 代理池给它几个 IP 时, 门的间隔是 5 秒除以 IP 数, 在途上限是 IP 数; 每个 IP 仍隔 5 秒、同时最多 1 个 (`EXIT_SINGLE_FLIGHT_HOSTS`, 路由的限速桶与名额保证). 429 冷却 (整站暂停时门不冷却): 只有一个 IP 时冷却整个门 (取 `Retry-After`, 没有就 60 秒, 封顶 3600 秒); 有几个 IP 时由路由冷却那个出口并换出口, 全部出口都在休息时门才停到最早恢复的一个. 冷却期内排队中的和新来的请求直接以 `rate_limited` (`detail="cooldown"`) 失败.

## 观测与界面

- http exchange 的 `exit` 字段: 池内记出口名, 池外记 `direct` / `site` / `global`. 日志只写出口名, 不写地址; `ExitSpec.proxy` 不进 `repr`; 池出口地址里的 `?token=` 之类 query 凭据由 `secret_scrub` 登记脱敏.
- `GET /api/network/exits` 返回当前路由在用的出口的不可达秒数 (取各 host 的最大值) 与各主机冷却秒数 (进程内状态, 重启清空), 以及 `buckets`: 各限速桶 (主机 × 出口标签) 现在的排队数与近 1 小时 / 24 小时发出数 (排队多的在前; 24 小时内没发过、也没人排队的不列); 网络设置页「代理池」块顶部的「出口状态」卡片每 15 秒刷新, 限速桶最多列 20 行. 同一接口的 `surfshark` 与 `paused` (整站暂停的主机) 由「Surfshark 节点」块顶部的卡片显示; 节点选择框 (`x-widget: SurfsharkNodePicker`, 列表字段多选, 字符串字段单选) 的选项取自 `GET /api/network/surfshark/nodes`, 没有选过节点时展开才取.
- 站点设置的出口选择器 (`ProxyExitPicker`, 也用于 `network.default_exits`) 与「浏览器后端」同形态: 可拖动排序的芯片, 未选项是虚线「+ 名字」芯片. 选项取自**已保存**的 `network.proxy_exits`; 名字不在池里时黄色提示, 条目照留.
