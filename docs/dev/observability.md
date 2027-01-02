# 可观测性

> 入口: `src/amane/observability/` — `logging.py` (进程级三流) + `recorder.py` (单任务 Recorder).
> 任务系统见 [task-system.md](task-system.md).

## Recorder

`Recorder` 是任务可观测的顶层门面: 创建 `{log_dir}/tasks/task-{id}/`, 安装带 `TaskIdFilter` 的 `task.log`, 缓冲出站 HTTP 并按策略落盘 `http/`, 写入配置快照 / scrape 摘要 / manifest. 其**叙事 API** (`info` / `warning` / …) 内部经由 structlog, 与进程级日志同一管线.

scrape 等 handler 只调用 `current()`; 其它代码仍可直接使用 `logger`, Worker `begin` 后同样写入同一 `task.log`. WebClient 经由 ContextVar 透明接入 HTTP. Worker 只负责 `Recorder.begin` / `finalize`.

## 三流日志 (进程级)

`observability/logging.py` 把 structlog 同时输出到三处, 另有一条 EventBus `log` event 流转到前端 Logs 页:

| 流 | 文件 | 内容 |
|----|------|------|
| 应用日志 | `app.log` | 服务整体: 启动、配置变更、调度 |
| 请求日志 | `request.log` | HTTP 请求: 路径、状态码、耗时 |
| 任务日志 | `logs/tasks/task-{id}/task.log` | 单任务全生命周期 (Recorder 安装) |

**轮转**: `app.log` 与 `request.log` 用 `RotatingFileHandler`, 大小与保留个数来自冷配置 `ColdSettings.log_max_mb` / `log_backups` (环境变量 `AMANE_LOG_MAX_MB` 默认 10、`AMANE_LOG_BACKUPS` 默认 5), 由 `bootstrap` 传给 `setup_logging(max_mb=, backups=)`; 超出保留个数的最早日志被丢弃.

(fork) 处理器是 `observability/rotation.py::KeepingRotatingFileHandler`: 热设置 `logging.app_log_keep_days` (默认 7) 大于 0 时, 最后写入在这么多天以内的历史文件超过个数也不丢; 当前文件改不了名 (Windows 上别的进程开着) 时这次不轮转、不动历史 (标准库会每写一行把历史往后挪一次, 最后挤光); 丢掉历史文件记 `rotated logs removed`, 启动时记 `log files present` (个数、大小、最早写入时间). 日志保留清理的 `log retention round` 逐个列出删掉的日志文件、大小、新旧与规则, 任务目录记个数与字节.

(fork) **写盘在单独线程** (`observability/log_queue.py`): 磁盘忙时写文件与 flush 会让记日志的线程停几秒. 服务启动 (`bootstrap`) 在 `setup_logging` 之后把 `app.log` / `request.log` / stderr 处理器换到一个队列后面, 由单一写线程写. 排版仍在记日志的线程, 所以 task_id、异常文本、时间和先后顺序与直接写一致; `task.log` 与界面实时日志不经过队列. 队列超过上限后丢弃 WARNING 以下的并补记一条 `log records dropped` (带 `count`), WARNING 及以上照样入队、不丢不等; ERROR 及以上等写完再返回 (最多 0.2 秒, 磁盘卡住时只等一次). 正常退出时写完队列; 进程被强杀时可能丢最后几条.

**请求日志打点** (`api/middleware.py`): `LoggingMiddleware` 是最外层用户中间件 (见 [api.md](api.md)), 每个请求一条 `request completed` (info); 端点和内层中间件的**未捕获异常**在 Starlette 500 兜底前记 `request failed` (error, 含 traceback) 再重抛. 手动 `HTTPException` 在 `ExceptionMiddleware` 被转成响应, 只打 `request completed` + 状态码, 不会重复打 `request failed`. 降噪路径 (`/api/ws`, `/favicon.ico`, `/api/system/desktop` — 后者是菜单栏每 3s 轮询) 降为 debug. handler 不自行打点请求结果.

**打点约定**: Worker 在 `task started` 时打印 payload 全量; scrape 等 handler 用 `current().debug/info/...`. WebClient 的 `request retry` 是 info — 重试属预期路径; 最终失败的 `request failed` 在 Recorder 活跃时降为 debug, 结构化失败以 `http exchange` + `http/index.jsonl` 为准. `http exchange` 与 `http/index.jsonl` 的 `elapsed_ms` 只计真正发请求到收完 (含重试间隔), 等并发名额与限速许可的时间单独记 `queue_ms` (Q184; 旧记录里 `elapsed_ms` 含排队, 没有 `queue_ms`); 看「请求变慢」用 `elapsed_ms`, 看「被限速挤占」用 `queue_ms`.

## 数据库慢路径日志

`db/profiling.py::install_profiling` 注册在业务 SQLite 引擎上; 迁移连接、临时记录库与 r18 只读引擎不注册. 日志只进 `app.log` 与对应任务的 `task.log`, 不落库也不经接口下发 — 界面 Logs 页仅为实时缓冲, 历史只能取自这两处日志.

- **错误归口**: DBAPI 异常归为 `locked` / `disconnect` / `other` 三类, 分别限速; `handle_error` 返回 `None`, 原异常照常抛给调用方, 各调用点行为不变. `classify_db_error` 是锁类判定的唯一出处.
- **耗时**: 提交与语句各有阈值; 达阈值的提交附带本次事务的语句轨迹, 据此定位提交耗时的来源.
- **限速与计数**: 同一类别两次日志之间有最小间隔; 窗口内被抑制的条数由下一次日志的 `count` 交代, 因此日志里的条数即实际发生数.

(fork) 慢提交的时间大多在 SQL 之外 (`outside_sql_ms`) 时, 是事件循环被占住, 不是等锁: 看同一时间 `app.log` 里的 `event loop blocked` (`observability/loop_watch.py`), 它写明停在哪段代码; `watcher_late_s` 同样很大表示整个进程没得到 CPU.

(fork) 停住满 1 秒记 `event loop blocked` (之后隔一倍时间再记), 恢复时记 `event loop resumed`; 只想看长停顿时按 `blocked_s >= 3` 筛. 停住满 0.5 秒起每 0.25 秒取一次主线程位置, 两条日志的 `samples` 是「位置 -> 次数」(`resumed` 里是整段停顿的). `where` 只是第一次报出时的那一刻, 可能只是受害者; 按 `samples` 里次数最多的位置归类.

## Per-task 隔离

`ContextVar(task_id)` + 每 handler 一个 `TaskIdFilter`; `asyncio.create_task` 自动复制上下文. 生命周期: 删除任务时同步删除整个 `task-{id}/` (文件删除失败仅告警), `begin` 在 mkdir 后删除目录里已有的 `summary.json` — SQLite 可复用已删除任务的 id, 新任务不得沿用同 id 目录里残留的刮削摘要.

## 任务目录布局

`task-{id}/` 内: `manifest.json`、`task.json`、`summary.json`、可选 `raw_cache.json`、`http/index.jsonl` 与 `http/bodies/{seq}.*`、`task.log`. (fork) 设置快照 (`config.hot.json`, 已脱敏) 内容相同的只存一份, 在 `{log_dir}/tasks/config/{编号}.json`, `task.json` 的 `config_hot` 记编号; 旧任务与导出包是任务目录里自带的 `config.hot.json`, 读取时它优先 (`shared_config.py`). 日志保留那一轮把已结束任务的旧副本转成同样的形式, 并清掉没人引用的共用副本.

密钥: **任务目录不存任何密钥原值**, 旧版本写过的 `.secrets.hot.json` 见下.

导出: `GET /api/tasks/{id}/record` → `task-{id}-record.zip` (永远是脱敏记录, 没有带密钥导出; 旧的 `include_secrets` 参数已移除, 传了也被忽略), 仅终态可导出. (fork) 打包时文本文件里的个人信息换成占位 (`observability/export_redact.py`): 本机盘符路径的盘符 (任意盘符含映射盘, 换成 `[盘N]`, 同一次导出同一盘符同一编号, 后面的目录与文件名保留)、用户目录里的用户名、局域网 IP 与主机名、UNC 主机名、本机名; 路径与网址的其余结构保留, 磁盘上的记录不改. 界面读任务结果的 JSON: 站点明细在任务结束时经 `Recorder.site_outcomes()` 写进 SCRAPE / ACTOR_SCRAPE 的结果 (失败侧来自 handler 的失败返回, 或 worker 崩溃 / 取消时 `TaskHandler.failure_result` 的补交; 边界见 [task-system.md](task-system.md) 的结果侧), 与 summary.json 是**同一结构** (`SiteOutcomeRecord`) 的不同序列化, `detail` 在入结果前截断并置 `detail_truncated`, 完整文本只留在记录里; 结果不解析任何文本. 出站 HTTP (含 ORGANIZE 缺资源时的 `acquire`) 只写入 `http/`, **不是**站点 outcome.

`GET /api/tasks/{id}/log?limit=` 读取 `task.log` 尾部 (默认与上限 5000 行), 逐行解析为与 WS `log` 事件同形的条目 (`context` 承接额外字段); 坏行跳过, 文件缺失返回空页. 记录导出包含完整 `task.log`.

### 分层

| 问题 | 位置 |
|------|--------|
| 番号 / 终态错误 / payload | `task.json` |
| 资格站 / 调度顺序 / 站点结果 (含失败原因) | `summary.json` |
| 每次出站 HTTP (刮削 / Feed / ORGANIZE acquire) | `http/` |
| Hot 切片 | `config.hot.json` (共用副本, 见上) |
| 过程叙事 | `task.log` |

Feed 失败记在源的 `last_error`, 不写入站点 outcome 表.

### 站点结果单一导出

站点级结果 (成功 / 失败 / 缓存命中) 是任务事实的一手结构化数据. `Recorder.record_site_outcome` 是落盘 API; **来源 fetch 的记账只发生在** `invoke_source` (`observability/source.py`): 有数据 → OK, `None` → `no_usable_metadata`, `SourceError` → 异常上的 `reason` / `http_status` / `detail`, 其它 `Exception` → `unexpected` (继续其它源). 响应结构不符合读模型属 `parse_error`, 必须抛 `SourceError` 并带字段路径; 返回 `None` 会被记成 `no_usable_metadata`, 具体原因随之丢失. 影片聚合与演员 Handler 均经由它, 爬虫和插件不 import Recorder. 同站点多次上报按语义合并 (outcome 取更差), 已写入的 `reason` / `http_status` / `detail` 不被后续兜底覆盖. `FailureReason` 是封闭枚举 (`net/errors.py`, 与前端 i18n 对应), 自定义句子只写入 `detail`.

**新增字段时只修改一处**: 扩展 `SiteOutcomeRecord` 字段 → 上游上报点补参数 → summary.json 与任务结果 / 前端同步获得, 无需跨层拼接字符串. SCRAPE 的 `config.hot.json` 含 `scraping` / `network` / `llm` / `nfo_import` / `r18` / `plugins`, 插件配置按字段名中的 `api_key` / `token` / `secret` / `password` / `cookie` / `credential` / `dsn` 规则脱敏.

### 落盘时机

| 内容 | 时机 |
|------|------|
| `task.json` + 设置快照 | `begin` |
| HTTP body | 失败时; 或 `logging.debug_capture=true` |
| `summary.json` / `manifest.json` | `finalize` |
| 图片 `get_bytes` / `download` | 只记 meta |

`logging.capture_body_max_mb` (默认 256) 是每个任务在内存里留存的 HTTP 正文上限: 超过时丢掉最早的正文, 元信息保留并在 `body_note` 标明 (fork).

`logging.debug_capture` 位于 `logging` 段; Worker 对所有任务类型在 `finalize` 时读取该开关, 不是刮削专属.

### 脱敏

默认脱敏 (`manifest.redacted=true`), 占位符 `***`; HTTP 索引不收录 Cookie / Authorization; 任务目录 (含启动器移入 `archive/` 的旧日志) 不保存配置里的密钥: `config.hot.json` 只留 `***` 占位, 需要密钥时一律从当前配置现取 (Q116). 防线有三层, 各自的边界要分清:

1. `redact_hot`: 结构化脱敏 `config.hot.json`. 逐段处理已知密钥字段, 再对整份配置兜底: 值是 http(s) / socks / ws URL 的一律去掉 userinfo 并遮蔽密钥类 query 参数; 键名命中 `secret_scrub.is_secret_key` 的字符串字段整体打码. 这一层只管配置快照.
2. `secret_scrub` 的已知密钥值替换: `ConfigManager` 加载 / 变更 / 回退配置时只读收集配置里的密钥值 (登记门槛按字段分两档: 名字明确是凭据的字段 -- password / previous_passwords / read_password / api_key / api_token / token / secret / dsn / proxy 里的密码、以及 URL 里的密码与 query token -- 只要不少于 6 个字符就登记, 纯数字、纯字母、中文密码都算; cookie 值才做普通词检查: 不少于 12 个字符, 或不少于 6 个字符且不是纯字母 / 纯数字、至少含两类字符. 含 `://` 的值只登记其中的凭据部分 -- 密码、`user:pass`、密钥类 query 参数的值 -- 不登记整串 URL, 所以没有凭据的代理地址在日志里原样保留; 默认的 `read_password` 与 `read_user` 同名时也不登记), 编译成一个正则; 日志链 `SHARED_PROCESSORS` 末尾的处理器、`Recorder` 落盘 JSON 和 `http/index.jsonl`、worker 的崩溃错误文本都用它把已知值换成 `***`, 并把键名像密钥的日志字段整体遮蔽. 这是**兜底**: 只认配置里登记过的值, 认不出的新密钥、转义后不再逐字相同的值、低于 6 字符的值、HTTP 响应正文里的内容都挡不住, 不能代替不往日志里写密钥. `raw_cache.json` 是上游原始数据, 回放要用, 所以不做按值替换 (按值替换会把普通词 cookie 之类改坏回放输入, 其中本就没有配置密钥); 失败任务入库的 `result.error` 字段会过一遍 `scrub_text`.
3. 测试 `tests/observability/test_task_dir_no_plaintext_secrets.py`: 按 `HotSettings` 模型结构自动给所有密钥 / URL 类字段填假值, 跑真实 worker + Recorder (含抛出带 `repr(hot)` 的异常), 扫描任务目录、归档副本、导出包和 `app.log`.

旧版本 (Q116 修复前) 在每个有密钥的任务目录里写过明文 `.secrets.hot.json`: 新版本不再写, `begin` 遇到同 id 目录里的旧文件会删掉并记一行 info, 导出包永远不含它; 已存在的旧文件不会被自动清理, 用 `scripts/list_plaintext_secret_files.py DIR...` (只读, 只列路径 / 大小 / 时间 / 字段路径, 不含值) 清点后由使用者决定. 回放 (`just repro`) 只读 `config.hot.json`, 不依赖旁路文件, 要在线访问需用当前配置补全占位符.

凭据字段在配置模型上标 `x-secret`, `redact_hot` 按标注统一遮蔽 (`config/secrets.py::redact_secrets`), 新增凭据字段标注即可, 不必在 `observability/redact.py` 里另行登记; 几个旧 section 另有逐段处理, URL 类的值和键名像密钥的字段还有兜底. 代理与 DSN 是复合值, 走 `redact_proxy` / `redact_dsn` 保留结构只脱凭据: 代理留 `***@` 在 userinfo 位置, DSN 保留用户名, 以便读记录的人看出该字段被改过; 解析失败整体打码. 没有凭据的值原样保留, 不因脱敏多出标记. `tests/observability/test_redact.py` 的标记串与占位符用例覆盖全部任务类型, 漏改会直接失败.

### 回放 CLI

经 `just repro` (或 `python -m amane.observability`) 回放: 有 `http/` 且未 `--online` 时使用 Offline 模式 (`ReplayWebClient` + `ScrapeHandler`), 否则 Online. v1 仅 `type=scrape`, 只读取 `http/` 与 `task.json`, 不依赖站点结果结构化字段.

### 非目标 (v1)

ORGANIZE / REFRESH 全量回放、浏览器 HAR、回放写生产 DB / 移动用户媒体. 浏览器渲染不经 `http/` 记录 (本地引擎不使用 `WebClient`; solver 的 `/v1` 调用只记 meta, 响应正文不落盘), 含渲染来源的任务在离线回放中该来源必然失败, 需 `--online`.

## 排障速查

| 症状 | 排查 |
|------|------|
| 无 task.log | worker 未 claim 或 Recorder 未 begin |
| 日志串任务 | `create_task` 是否传播 context |
| 前端 Logs 不更新 | WS / EventBus 启动顺序 |
| 离线回放 | 导出后 `just repro <path>` |

## 旧 NFO 兜底的日志事件 (2026-12-19)

均为刮削日志里的 INFO / WARNING 事件 (字段名为日志上下文):

- `legacy nfo imported`: 读了视频旁的旧 NFO 并按「只补网上没有的」兜底 (`path`, `filled_from_nfo`, `online_found`).
- `legacy nfo skipped: own output`: 视频旁的 NFO 是 Amane 自己写的, 整份不读 (`path`); 第一层记一条 `own_output` 尝试.
- `legacy nfo snapshot applied`: 没读文件、用库里 `local_nfo` 快照做同样的兜底 (`filled_from_nfo`, `old_reviews`).
- `legacy nfo snapshot fallback failed, plain scrape` / `legacy nfo snapshot fill failed, plain scrape` / `stored legacy nfo snapshot unusable` (WARNING): 兜底出错, 退回普通刮削.
- `masked field source swapped`: 打码还原不了, 换成网上干净写法的来源 (`field`, `from`, `to`).
- `field review retry: rescrape without legacy nfo judgement`: 审核页「重试」对旧 NFO 字段待审提交了不联网的缓存重刮 (`metadata_id`, `fields`).

## 跨站一致性重取的日志事件 (2026-12-19)

- `same number consensus`: 同号多部片按独立站点组多数定片 (`winner`, `losers`, `groups`, `refetch` = 这次带线索重取的站, `needs_rescrape` = 选错片但这次只读缓存、没联网重取的站). 离线重算 / 离线采用 / 只补抓别的站时 `refetch` 恒为空, 站名进 `needs_rescrape`.
- `same number consensus refetched`: 重取后换了结果的站 (`site`).
- `recompute rescrape submitted`: `POST /api/recompute/rescrape` 把离线重算标了「需要定向重刮」的影片排成只重刮那些站的刮削 (`run_id`, `matched`, `submitted`, `skipped`); 联网只发生在这些排出来的任务里.

## 整批审核修补的日志事件 (2026-12-19)

- `series decided among unofficial sources` (INFO, 聚合): 官方没给系列、非官方各站说法不同时按独立站点组多数取 (`outcome` = `majority` / `tie`, `sources` = 参与判断的来源键); 打平时所有候选 (含罗马字写法) 都拒掉, 系列留空.
- `series candidate rejected` (INFO): 系列闸拒掉的某个来源的值 (`source`, `value`, `reason`).
- `given-name cast replaced by full names` (INFO, 聚合): 只写名的名单换成两个完整演员表来源一致给出的全名 (`credits` 原署名, `names`, `sources`).
- `series reopened` (INFO, 聚合): 第二段到的来源让已取的系列过不了闸 (多是截断写法遇到官网完整写法), 清掉本轮重取 (`source` = 原取值站, `reason`).
- `facet dedup group held out of batch confirm` (INFO, 分类重名查重): 大模型判同的组带了原自动合并的护栏标记, 进待审但「建议批量确认」排除 (`kind`, `names`, `confidence`, `hold` = `pruned` / `variant` / `studio` / `id` / `declined`).
- `rescue failure marked permanent` (INFO): 兜底站失败按固定失败记 (目前只有存档站查无此片) (`site`, `metadata_id`, `reason`); 请求失败类的固定失败机制保留 (照样计站点健康, 连续失败到阈值转站点故障), 但 hmv 年龄空壳页已改为站点故障、不再按影片记固定失败 (见下).
- `rescue permanent rows revived after site recovery` (INFO): 站点恢复时把这次连续失败期间固定下来的请求失败类行转回暂时失败随补抓重试 (`site`, `rows`); 复活的行 (`rescue_failures.source = revived`) 补抓再失败直接回到固定失败, 不计站点健康.
- `LLM model not found, not retrying` (WARNING, 翻译): 404 记成模型不存在; 新增 `endpoint` 字段 = `<api_type>/<主机类别>:<路径形状>` (主机类别 loopback / private / named / remote / unset, 路径形状 v1 / root / other), 不含主机名、端口、密钥.
- `actor source adoption invalidated: page changed` (INFO, 演员刮削): 人工 / 批量「确认是同一人」时记下的页面快照指纹与这次取到的页面对不上, 确认失效, 该站回到按作品核对判定 (`site`).

## 第十六批 A2 的日志事件 (2026-12-20)

日志默认级别 INFO; 原来占日志一半的三种 DEBUG 记录合成每部片一行 INFO. `logging.debug_modules` 可按模块临时开 DEBUG (叙事日志的 `logger` 字段现在是产生它的模块, 不再一律是 `amane.observability.recorder`).

- `fetch graph defined` (INFO, 聚合): 一张抓取图第一次出现时完整写一次 (`graph_id`, `graph`); 同一张图之后不再重复写.
- `fetch plan` (INFO, 聚合): 每部片一行汇总, 取代 `fetch graph built` / `fetch phases` / `source skipped by number routing` / `rescue sources` (`graph_id`, `first` / `second` = 两段取的节点, `routed_out` = 被番号路由剔除的站, `rescue_sites`, `rescue_fields`).
- `settings changed` (INFO, 设置): 每次落盘的设置改动 (`paths` = 改动的叶子字段路径, `count`, `truncated`, `source`); 只记路径, 不记任何值 (密钥 / cookie / 地址一律不进日志).
- `debug modules changed` (INFO): `logging.debug_modules` 变了 (`modules`).
- `recompute finished` (INFO, 离线重算): 一次离线重算跑完的汇总 (`run_id`, `scope`, `total`, `done`, `same`, `differs`, `needs_model`, `failed`, `no_online_source`, `top_fields`, `duration_s`, `processes`).
- `translation backend paused` / `translation backend ready` (INFO, 翻译看守): 翻译连不上 / 模型不存在时合闸 (`reason` = `service_down` / `model_missing`), 条件满足开闸 (`why`, `paused_seconds`); `translation service start requested` / `translation service restarted with models directory` (`ok`) 是软件起 / 按正确环境重启本机翻译服务; `translation service auto start rejected` / `auto restart rejected` (WARNING) 是被拒 (没交给软件管理等); `local translation service starts without a models directory` (WARNING): 起服务时设置与环境里都没有 `OLLAMA_MODELS`.
- `auto retranslate waiting for translation backend` (INFO): 翻译后端在等条件, 自动重译这一轮不排 (不耗重译次数).
- `product sold out` (INFO, hmv): 商品页 302 到下架页, 认成该站没有 (不是失败, 不计站点健康).
- `site paused: anonymous login wall` (WARNING) / `site resumed: anonymous login wall cleared` (INFO): 没配登录 Cookie 的站 (如 javdb 游客) 在搜索页连续撞登录墙到 `scraping.anon_wall_threshold` 次, 整站暂停 `scraping.anon_wall_cooldown_minutes` 分钟 (`site`, `reason` = `anonymous_login_wall`, `streak`, `cooldown_minutes`, `until`, `probe` = 是否是冷却到期后的探测又撞墙); 暂停期间请求在发出前被拦 (outcome `login_required`, detail `anonymous_login_wall`, 不算失败、快照冻结). 只读状态 `GET /api/sites/pauses`. 无码条目详情页游客本来就是登录页, 不计入.

## 第十六批 B 组的日志事件: 连接状态

连接状态 (设置 › 账号与密钥, `GET /api/connections`) 的判定规则在 `connections/rules.py`, 事实来源与观察记录在 `connections/`; 观察记录落盘到数据目录下的 `connection-status.json` (只有状态码、时间与固定类别, 不含 cookie / 密钥 / 账号).

- `login check` (INFO, 登录检查): 每 30 分钟的定时检查与手动「测试登录」各一行 (`site`, `trigger` = `scheduled` / `manual`, `state` = `logged_in` / `logged_out` / `unknown`, `reason`). 站点被暂停 (账号停用、登录熔断、请求预算用完、匿名登录墙冷却) 或没配 cookie 时不请求也不记.
- `login check failed` / `connection check tick failed` (WARNING): 一次检查或一轮检查抛了意外异常 (带堆栈), 不影响下一轮.
- 刮削取到的页面里认出的登录标记 (已登录 / 未登录) 和需要密钥的来源的请求结果 (密钥被接受 / 被 401 403 拒绝) 只进状态页的「最近检查」记录 (同一状态 30 分钟内只记一条), 不单独写日志; 登录失效熔断与账号停用仍由原有事件记录.
- 登录窗口登录成功也记一条「已登录」(`trigger` = `login`, 窗口用与测试登录同一套标记判定), 之后广播 `connections.changed` (`connections/notify.py`, 论坛登录成功同样广播); 前端收到它或 `config.updated` 就重新取状态页 (`web/src/lib/connection-signals.ts`), 不等 60 秒轮询. 这类带 `type`、没有 `message` 的 `log` 事件是控制事件, 不进日志列表.
