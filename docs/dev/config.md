# 配置系统

> 入口: `src/amane/config/`. 本文记录 Cold / Hot 分层、进程内 rebuild 与配置项增补规范.
> 启动编排见 [architecture.md](architecture.md).

## Cold / Hot 分层

`src/amane/config/manager.py` 把配置划分为两份:

- **ColdSettings** (`AMANE_*` 环境变量) — 路径类、安全边界等进程级绑定. 修改后必须重启, 因为 `data_dir` 等会派生出 SQLite 路径、TOML 路径、resources 目录.
- **HotSettings** (TOML, 经 `PATCH /api/config` 写入) — 行为参数. 多数变更经由 `AppRuntime.apply_rebuild()`, 不重启进程.

`data_dir` 不允许放入热配置: 切换目录须迁移 DB、resources 与未完成任务. 判据是 Cold = 派生路径 / 进程级绑定, Hot = 行为参数.

## API token (`AMANE_TOKEN`, Cold)

API 鉴权是冷配置: 中间件在请求路径上, 不能在进程内 rebuild 中替换.

- **未设置 (auto, 默认)**: 启动时生成随机 token 并持久化到 `data_dir/token` (0600, 重启复用). 除 `middleware.py::_TOKEN_EXEMPT` 登记的路径外, `/api/*` 需 `Authorization: Bearer` 或中间件下发的 HttpOnly SameSite=Lax cookie; 浏览器侧全部经由 cookie, token 不落 localStorage, 不出现在 URL 与访问日志. 启动日志打印 token, 容器从 `docker logs` 取.
- **`AMANE_TOKEN=off`**: 显式关闭, 仅当反代已实现等价鉴权时使用.
- **`AMANE_TOKEN=<value>`**: 显式 token.
- (fork) `data_dir/token` 或 `data_dir/image_token` 为空 (或只有空白) 时按没有文件处理: 重新生成并记警告. 关闭鉴权只能用 `off`. token 文件写不进去时启动失败, 错误里写明文件路径和处理办法.

(fork) `AMANE_UI_LAUNCH=off` 关掉本机拉起浏览器配对 (Docker 镜像默认关); `AMANE_ALLOWED_HOSTS` 补充主机名白名单. 界面凭据与无人模式的可调数值在设置 `access.*`. 见 [api.md](api.md)「界面专属凭据」.

信任边界: 持有 token 即视为用户本人 (审批名单里的写接口另要界面凭据或同意原话), `safe_dirs` 只作纵深防御, 同机能读 `data_dir/token` 视为已信任. `AMANE_SAFE_DIRS=ALLOW_ALL` 关闭路径边界 (桌面壳默认); Docker 与无哨兵时仍按目录名单约束. 桌面 argv 取得 token 的方式见 [desktop.md](desktop.md).

### 图片 token (`AMANE_IMAGE_TOKEN`)

无法附加请求头的消费方 (Jellyfin / Emby 宿主的裸 HttpClient、直嵌图片的浏览器) 使用独立凭证读取资源.

- 取值规则与 API token 相同: 未设置时自动生成并持久化到 `data_dir/image_token` (0600), `off` 关闭, 显式值直接采用; 启动日志打印. `AMANE_TOKEN=off` 时不生成.
- 只对 `/api/resources/*` 的 GET 请求生效, 经 query `token` 或 `Authorization: Bearer` 传递; 主 token 与 cookie 的行为不变, 且优先于图片 token.
- proxy 在该 token 下只从缓存读取, 契约见 [api.md](api.md).
- 该 token 出现在 URL 中 (浏览器历史、宿主数据库、反向代理访问日志); Amane 自身请求日志只记录路径.

## 进程内 rebuild

`AppRuntime._rebuild()` 重建依赖 HotSettings 的对象链:

```
RateLimiters → WebClient → HttpClient → CrawlerFactory
  → Handlers → AsyncWorker
  → PlaybackFactory (独立码流客户端)
  → AgentService.rebuild (仅换 Agent 工厂 / 缓存参数)
```

`logging.level` 在 rebuild 内直接修改 logger, 不依赖对象重建. (fork) `logging.capture_body_max_mb` (默认 256, 1–10240) 是每个任务内存里留存的 HTTP 响应正文上限, 任务开始时读取; 并发任务各算各的, 总占用相加.

日志保留 (用户 2026-12 定, `observability/log_retention.py`): (fork) `logging.app_log_keep_days` (默认 7, 用户 2026-12-31 定; 0 ~ 3650, 0 = 只按个数): `app.log` / `request.log` 的历史文件至少保留几天, 大于 0 时超过 `AMANE_LOG_BACKUPS` 个也不丢、也不按 `retention_days` 清 (总量上限仍有效), 每次轮转读当下值; 占用约为「天数 x 每天的日志量」. `logging.retention_days` (默认 7)、`keep_below_value` + `keep_below_unit` (默认 1 GB)、`max_total_value` + `max_total_unit` (默认 30 GB, 单位 KB / MB / GB, 1 KB = 1024 B, 「全部保留」不得大于上限). 日志目录总量不超过「全部保留」时不删; 超过时先删早于保留天数的条目 (最旧的先删, 删到不超过「全部保留」为止), 仍超过上限再不管天数从最旧的删. 可删条目: 已结束任务的 `tasks/task-{id}`、轮转出去的 `app.log.N` / `request.log.N`、旧启动器留下的 `archive/<YYYYMMDD-HHMMSS>` (只认这个名字格式, `archive/` 下其它东西只计总量不删); 当前日志、排队中 / 执行中任务的目录、修改时间在 10 分钟内的条目只计总量不删. 数值上限 10 TB (不接受 inf / nan), 天数上限 3650. 由 `TrashJanitor` 循环执行 (启动后 2 分钟, 之后每 6 小时), 读当下设置, 改动无需重启.

**不重建的对象**: `Repository`、`EventBus`、`WatcherService`、`FeedService`、`ResourceStore`、`TranslationCache`、`ProxyFailureCache`、`AgentService` 内的 `ResultCache` — 它们的状态是会话级的 (DB 连接池、WS 客户端、watchdog observer、feed 轮询循环、资源去重表、译文缓存、负缓存、交付结果缓存), 重建会切断现有连接或丢弃缓存句柄. `_rebuild()` 只把新 `WebClient` 交给 `FeedService.set_web_client`.

`watcher.use_polling` / `media_extensions` / `debounce_seconds` 在 `start_app` 构造时一次性注入, **不随 rebuild 更新**, 修改 TOML 后须重启; Library 级的 `automation` / `ingest` / `cloud_path` / 路径 / `trailer_pattern` 等由 libraries 路由热更新, 与这三项无关. 契约见 [watcher.md](watcher.md).

Worker 替换不取消运行中任务: `_rebuild()` 构建新 worker 后旧 worker `retire()` (停止认领并退出主循环), 新 worker 立即开始认领; 旧 worker 的已认领任务继续运行, 清零后由后台释放其持有的 r18 句柄与浏览器池, 连续变更可同时存在多个退役 worker. 配置 PATCH、插件启用 / 禁用、插件安装 / 卸载 / 重新扫描都经由 `AppRuntime.apply_rebuild()`, 串行化这段替换. 归属以认领开始时刻为准: 变更发生时尚未结算的认领属于旧 worker, 每次退役至多带走一个旧配置任务.

**r18 只读引擎**: 只在 `hot.r18` 实际变化时重建. 旧引擎由 `R18Handle` 标记所有权, 等使用它的退役 worker 排空且无其它 worker 引用后由后台关闭; `AppRuntime.stop_workers()` 在关闭时负责当前句柄. 契约见 [task-system.md](task-system.md).

**浏览器池**: 只在 `network.browser` / `network.proxy` 变化时重建 (见 `src/amane/app/runtime.py::AppRuntime._rebuild`), 其余热重载复用同一实例以保留已解决的挑战会话; 被替换的旧池由 `_release_browser()` 在引用它的退役 worker 与此前退役的 worker 排空后关闭. 处理器在任务中途重取设置的规则见 [task-system.md](task-system.md) 的「任务中途取设置」.

## TOML 持久化

写 TOML 必须用临时文件 + `os.replace` 原子化 — 直接覆盖时写入中途进程中止会留下空文件. `tomli_w` 不接受 `None` / `set`, 持久化前须按 JSON 模式导出并剔除 `None` 与默认值.

`PATCH /api/config` 的合并规则见 `config/manager.py::_deep_merge` (`site_config` / `plugins` 条目内逐键, `rate_limits` 这类标量字典整体替换以便删除 key). (fork) 合并结果把已保存的凭据、各处代理、出口选择或代理池出口地址清空时, 调用方须确认 (`config/clear_guard.py`; 接口回 409, 请求体带 `_confirm_clear` 重交, 设置页弹窗), 程序内部写设置同样受管, 不得绕过; 保存日志记来源地址与 User-Agent (`api/routes/config.py::request_origin`).

## 校验与加载

所有配置子模型继承 `SettingsModel` (`extra="forbid"`): PATCH 里任意层级的未知键、`llm.field_prompts` 的非翻译字段键、`llm.translate_fields` 的非翻译字段取值都以 422 拒绝, 不允许静默忽略. 新增子模型必须继承它, 不得直接继承 `BaseModel`.

磁盘上的配置 (`config.toml`、任务记录的 `config.hot.json`) 经 `HotSettings.load_lenient` 加载: 校验严格度与 PATCH 相同, 只把「未知键」「不在枚举内的字典键」与 `_LENIENT_LIST_PATHS` 登记的列表项这三类错误改为剔除后重试, 每项记一条 warning (`config key removed on load`); (fork) 另剔除 `ui.cover_marks` 的非法取值 (`id` 不对的整项删), 把不存在的 `transcode.profile` 换成第一个档位 (记 `unknown transcode profile replaced on load`); 其它校验错误照常抛出. 删除或改名字段时不必保留兼容字段, 旧文件里的键在加载时被剔除, 下次保存后从文件消失. 迁移改写键名的 `model_validator(mode="before")` 照常保留, 它先于剔除生效.

`PATCH /api/config` 的顺序: `preview` 校验, 插件与路径校验, `ConfigManager.snapshot`, `update` 落盘, `apply_rebuild`. 重建抛错时 `restore` 按原字节写回文件并恢复内存配置, 再以回退后的配置重建一次, 响应 422. 重建失败不得留下已落盘的新配置, 否则下次启动同样失败.

`network.proxy_exits` (fork 代理池, 见 [proxy-pool.md](proxy-pool.md)) 的名字限小写字母 / 数字 / `_` / `-`, `direct` / `global` 保留; 站点 `proxy_exits` 与 `network.default_exits` 里引用的名字在池里不存在只记一条 warning (只写名字), 不拒绝保存; javdb / javlibrary 的 `proxy_exits` 写了多个也不拒绝, 运行时只用第一个. `network.rate_limits` 的键规范化为小写主机名 (去协议、路径、端口), 与 `WebClient` 取限速器时用的 `httpx.URL(url).host` 同一写法; 值须大于 0. `watcher.media_extensions` 规范化为小写、带前导点、去重.

`network.host_gate_actor_first` (fork, 默认开): 同一主机上演员与影片来源共用的主机门 (`crawlers/host_gate.py`: minnano、seesaawiki.jp、javdatabase) 排队时演员刮削的请求先取 (`ActorCrawler.fetch` 置 `priority_lock.actor_request`), 同级先来后到, 影片请求等满 60 秒 (`priority_lock.AGING_SECONDS`) 后与演员同级以防饿死; 间隔、在途上限、冷却不变. 随热重载对新建的出站通道生效; 关闭后与旧版 FIFO 完全一致. 排队实现见 `crawlers/priority_lock.py`.

`scraping.minnano_film_page_reuse_days` (fork, 默认 30, 0 = 关闭): 作品兜底来源 `minnano_film` 复用库里已有的 minnano 演员页 (留存页原文有效期 / 只复用网址), 逻辑见 [crawlers.md](crawlers.md) 的 `minnano_film` 条. `CrawlerFactory` 在 `build_network_stack(..., repo=...)` 里按它建 `MinnanoReuse` (0 或没传库 = 不建), 启动 (`app/bootstrap.py`) 与热重载 (`AppRuntime._rebuild`) 两处都传库; 随热重载对新建的工厂生效.

## 设置表单的 schema 扩展

扩展键清单与类型见 `web/src/components/schema-form/schema/types.ts`; 下列两个键是前后端契约, 后端经 `ApplyTiming` / `_visible_when` 写入, 前端在 `FieldRouter` 与 `FieldChrome` 消费:

- **`x-apply`**: 改动的生效时机, 取值 `restart` (观察器等只在启动时构造的对象读取, 须重启)、`next_import` (只在下一次 r18 导入时写入数据库角色)、`new_items` (只影响之后新处理的影片, 已整理、已刮削、已缓存的不重做). 只给叶子字段标注; 立即或经重建生效的字段不标. 设置页顶部的全局说明 (之后开始的任务用新设置, 在运行的任务接下来的步骤也用新设置) 对所有字段成立, 不用 `x-apply` 重复.
- (fork) 模型名字段用 `x-widget: "ModelPicker"`; 备用型号另给 `x-fallback-of` (同一段里主用型号的字段名), 下拉多出「同档上一版」「不用备用」「上一版」几项. `nfo_import.task_models` 用 `x-widget: "TaskModelTable"`.
- **`x-visible-when`**: `{"field": 兄弟字段名, "in": [取值...]}`, 同一父对象内该兄弟字段的取值 (按字符串比较) 在列表内才显示本字段; 隐藏的字段仍随表单提交, 值不被清空. 只用于对另一字段取值无意义的字段 (`nfo_import.cli_*` 只在 `provider=claude_cli` 时显示). 被其它功能共用的字段不得隐藏: `nfo_import.api_*` 同时供分类查重使用, 始终显示.

## 配置项增补规范

字段加在 `src/amane/config/manager.py` 对应 section model (全部配置 model 集中在该文件), 然后:

1. 需要 UI 展示时添加 `json_schema_extra` 的 `x-*` 扩展 (`x-*` 清单见 `web/src/components/schema-form/schema/types.ts`). 站点列表字段必须用 `site_roles` 的 schema 收窄 `items.enum`, 不允许直接暴露完整 `SiteName`; 站点级字段的 `x-visible-keys` 只列消费该字段的站点.
2. 若新字段影响限速 / HTTP / 爬虫 / LLM / handler 行为, 确认 `_rebuild()` 链能传播变更; 若影响 WatcherService 构造参数, 须标 `x-apply: restart`; 界面可改的字段必须有代码读取点, 不允许留下无效字段.
3. `just generate` 同步前端 schema, 并补 `web/src/i18n/` 翻译, 否则构建失败.
4. 设置字段 (`HotSettings` 叶子、`Library` 设置列、定时任务参数) 必须登记在 `tests/config/settings_coverage.py` 的 `BEHAVIOR` (配改值后行为变化的测试节点) 或 `EXEMPT` (写明无行为分支的理由); 总表测试 `tests/config/test_settings_coverage.py` 遍历全部字段, 未登记即失败. `PENDING` 是存量, 条数上限只许调低, 不得用于新字段.
5. 在设置页登记表 `web/src/components/settings-layout/layout.ts` 里把新字段放进合适的页 (阈值、并发、重试一类放进该块的 `advanced`); 新增 section 时同时在 `settings.json` 的 `tabs` 补名字. 没登记时 `pnpm check` (tsc) 报出缺的路径, 见 [fork-settings-layout.md](fork-settings-layout.md).

`x-frozen-keys` 全量 dict (`site_config` / `content_routes` / `field_language`): `default_factory` 只在整段缺席时生效; 文件里已有该字段但缺 key 时, 校验按代码枚举补默认并丢弃未知 key. UI 不能加 key, 不补则新项无法配置. `GET /api/config` 始终返回全集.

`content_routes`、`field_priority` 与 `field_blacklist` 的值允许第三方 `namespace.local` 来源 ID, 实际可用性由 `PluginManager` 校验; 已禁用或未安装的来源可以留在路由里, 刮削时跳过, 不阻断启动或配置写入. 插件自己的配置放入 `plugins.<source_id>`, 由插件提供的 Pydantic model 校验, 不放入 `site_config`.


`AMANE_SUPERVISED=1` 声明进程外监督者在场 (compose 与桌面壳设置). 不允许在无监督循环的 `amane.server` 内设置该变量, 否则 `exit 3` 会使进程退出且无人再次启动. 为真时 `POST /api/system/restart` 可用. 不探测 cgroup, 以免在 K8s 里误开应用内重启.

`AMANE_UPDATE_URL` 覆盖版本检查的 GitHub 地址 (空 = 官方 API 的发布列表; 指向镜像的 `/releases/latest` 也可以, 单条发布的响应同样接受).

## `rating` (Hot)

综合评分的取值方式与参数, 派生规则与重算时机见 [data-model.md](data-model.md). 配置经 `Repository` 构造时注入的读取器取得当前值, 写入路径不缓存; `AppRuntime._rebuild` 路径在 `rating` 段与上次不同时于后台重算全库, 新一轮取代未结束的上一轮.

## `scraping` 影片路由 (Hot)

`content_routes` 是按内容类型的**有序站点链**: 资格真值 + 该类型默认字段顺序 (即来源顺序). 实际请求的站点 ⊆ 此表, 空表则该类型刮削直接失败. 关闭某类型刮削须把该项设为空列表, 不允许删除 key.

`field_priority` 是稀疏字段例外: 只写需要提前尝试的站; 编译时与该类型路由求交后前置, 其余路由站点保序回退. `field_blacklist` 是稀疏字段排除: 只写该字段不采用的站. 二者同时列出同一站时以字段排除为准. `preferred_sites` 按类型给出首选来源, `preferred_fields` 给出适用字段 (单源标量字段, 不含演员与发行日期), 由 `aggregate.anchor_priority` 并入这些字段的 `field_priority` 之前再编译, 因此同样与路由求交并受黑名单剔除.

`local_nfo` (旧 NFO) 是合法的路由成员, 但校验时一律排到路由最后 (旧 NFO 只在网上完全没有值时兜底, 不能排在网上来源前面; (fork) 标签与系列不取旧 NFO); `field_priority` 里去掉 `local_nfo`; 不再有「按来源顺序定值的字段」设置 (`nfo_import.order_fields` 已删, 磁盘上残留的键读入时被忽略). 默认路由不含 `local_nfo`. `preferred_sites` 不接受 `local_nfo`. 不在该类型路由中的站无效, 也不额外发请求. 取值顺序与空值回退见 [task-system.md](task-system.md).

外部影片来源的 descriptor 参与路由校验: 声明 `content_types` 时路由类型必须在声明集合内, 声明 `metadata_fields` 时字段优先级与字段排除只能选择声明过的字段; `traits` 决定来源的多语言节点展开与聚合分段.

建图对编译后站点链的消费见 [task-system.md](task-system.md), 默认表取舍见 [content-routes.md](content-routes.md).

## `media_server` (Hot)

单服务器, `url` 与 `api_key` 齐备才启用; Emby 与 Jellyfin 接口同源, 不区分类型. 客户端不读 `network.proxy`, (fork) 也不读 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` 环境变量与系统代理 (不走代理, 密钥不经代理; 证书环境变量 `SSL_CERT_FILE` / `SSL_CERT_DIR` 照常生效), 单请求超时固定 30s; `api_key` 与其他密钥一样进 secrets 脱敏. 配置变更经 `_rebuild()` 重建 handler 后对新任务生效, 运行中的推送继续使用旧客户端.

(fork) 重定向到与 `url` 不同的协议、主机或端口时直接报错, 不向新地址发请求 (密钥与写入内容都不发); 例外只有同一主机 `http` 80 升到 `https` 443.

- **`playback_page_size`** (默认 500, 范围 20–2000): 读 Emby 播放记录时一次请求多少个影片条目; 服务器吃力或超时时调小.

## `actor_scraping` (Hot)

演员刮削与影片 `scraping` 分 section: 影片管线不读演员站列表, 演员任务也不读 `field_priority` / `field_blacklist`. 契约 (实现见 `ActorScrapeHandler` / `aggregate.actor`):

- **`profile_sites`** / **`image_sites`**: 资料来源与头像来源的顺序 (单源字段填空优先级, 头像优先于资料来源附图). 默认与 schema 枚举都是注册表里声明了对应能力的插入序, 不在配置层手写站点名单.
- **`download_images`**: 是否经 ResourceStore 缓存头像 (URL 仍为远端 locator).
- **`auto_scrape`**: 影片刮削成功后自动链式入队该片演员的 `ACTOR_SCRAPE` 任务; 见 [task-system.md](task-system.md).
- **`auto_push`**: 演员刮削成功后链式入队该演员的 `ACTOR_PUSH`; `media_server` 未配置时静默跳过, 推送失败不回溯父任务.
- **`gfriends_repo`**: gFriends 仓库 URL, Filetree 缓存与 ETag 记录都位于 `data_dir`.

跨角色站点写入会被 section validator 拒绝. 发请求前仍按 `Actor.gender` 与站点性别覆盖再过滤 (见 [crawlers.md](crawlers.md)).

## `semantic` (Hot)

只有 `auto_maintain`: 打开且视觉塔就绪时, 图片变化的条目立即增量重算且视觉塔常驻; 否则只删变动图片的旧向量, 等下次索引重建.

模型身份是代码常量 (`src/amane/semantic/models.py` 的 `DEFAULT_SPEC`), 不进配置: 换模型 = 换清单, 旧模型的向量按清单的 `(name, version)` 保留. 两个塔分别判断就绪 — 检索要 tokenizer + 文本塔, 索引要视觉塔, `/semantic/diagnostics` 的 `search_ready` / `index_ready` 各对应一个; 检索未就绪时 503. 只有 `SEMANTIC_INDEX` 任务会下载缺失文件到 `{data_dir}/models/` (断点续传 + SHA256 校验), 检索与增量维护只认本地文件. 后端按平台决定 (macOS Core ML, 其余 ONNX Runtime); 分发精度: 视觉塔只发 fp16 (量化后余弦明显掉点), 文本塔 Core ML 用 8bit palettization (p8)、ONNX 用 fp16. 文本塔空闲超时后释放.

## `discard` (Hot)

`rar_path` (Rar.exe, 默认到常见安装位置与 PATH 里找; 要 7.12 及以上, 低了健康检查 `GET /health` 的 `warnings` 里提示, 只给已登录的请求)、`archive_root` (本机的等待上传文件夹, 空则功能不可用; 与 115 上的 `cloud115.archive_root` 无关)、`password` (默认密码, 网盘原档也用它) 与 `video_password` / `data_password` / `internal_password` (空则用默认; 四个都空不加密)、`recovery_percent` (0 到 10)、`preset_reasons` (新原因由弃置接口自动并入). `archive_root` 必须是绝对路径, `PATCH /config` 另校验它不在任何媒体库之内也不包住任何库 (422). 用过的密码各有编号存在隐藏字段 `keys` 里 (服务端维护), 密码字段都属密钥, 进 secrets 文件并在任务记录导出里脱敏. 流程见 [task-system.md](task-system.md) 弃置, 包与钥匙见 [fork-discard.md](fork-discard.md).

`cloud115.replace_blocking_tasks` (默认关): 重下时 115 说下载列表里已有同样的任务、而那条任务的结果不能用时, 关着时件停在 `old_task` 等用户确认, 打开后直接撤掉那条任务 (不删文件) 并重下. 流程见 [cloud115.md](cloud115.md) 云下载.

## `facet_dedup` (Hot)

`min_confidence` (默认 0.8, 0 到 1)、`auto_merge` (默认开)、`sync_nfo` (默认开; 只管用户自己发起的合并 / 改名, 自动入口不写媒体库)、`actor_name_check` (默认开, 演员查重时到 sougouwiki 核对艺名)、`llm_auto_merge_kinds` (已停用, 界面不显示: 大模型分出的组一律进审核页, 比对键相同的组由 `auto_merge` 管). `auto_after_batch` (默认开, (fork) 台账 Q210: 一个请求分组里做完的 SCRAPE / REFRESH 任务不少于 5 条 (演员刮削不算)、分组全部结束 (搁置类型 `held_types` 的任务不算没做完)、且全局没有排队 / 运行中的刮削后, 自动排导演查重、演员查重 (不核对艺名, 两者带 `auto_only_key`: 只自动合并比对键相同的, 不调大模型, 打码还原与规则候选进审核页, 待审只追加) 与演员站点 id 核对 (`ACTOR_DUP_MERGE`, 强证据自动合并、弱证据进审核页), 外加系列、制作商、发行商、标签查重 (带 `deterministic_only`: 不调大模型, 比对键、DMM 系列编号、期号、复合片商、写法变体、打码还原这些不靠大模型的自动合并照做, 相近写法与差一两个字的候选不找、留给手动查重, 待审只追加; 12-21 起), 每个分组只排一次, 进「零散任务」组; 口径与实现见 `scheduler/post_batch_dedup.py`). 刮削写入导演时按比对键归到已有同键实体 (`db/repos/director_align.py`, 与片商 / 系列 / 标签同一时机), 防止新增只差全半角 / 大小写 / 中点的重复导演 (不做简繁转换、纯拉丁字母名字不并、用户驳回过的组不并、落点被分类规则改名则保留原写法, 每次归并记 info 日志). 大模型凭据与请求方式 (`provider`) 沿用 `nfo_import`, 不另设. 流程见 [task-system.md](task-system.md) 分类重名查重.

## `facet_names` (Hot)

`enabled` (默认开, 关闭后「同步片商 / 厂牌名」任务只记日志, 已有的自动规则照常生效)、`studio_order` (默认 manual, en, ja)、`publisher_order` (默认 manual, dmm, ja)、`sync_after_r18_import` (默认开, r18dev 数据包导入成功后自动跑一次)、`exclude` (`studio` / `publisher` 各一份写法名单, 默认空: 列在里面的写法和只差全半角、标点 (比对键相同) 的写法都保持原样, 不写自动规则、不改名不并入; 已有的这类自动规则同步时删掉, 库里已改的名字不改回). 取值顺序里 `manual` 是人手建的 alias 的目标 (以后加的中文名), `en` / `ja` 是 r18dev 牌子的英文 / 日文名, `dmm` 是库里属于这个牌子的片在 DMM 快照 (`Metadata.raw["dmm"]` 的 publisher / studio) 里最常见的写法 (同票按片数再按字典序; 定下后只有新写法超过 2/3 且至少 3 部才换; 库里没有 DMM 快照的牌子顺序往下退), 取第一个有值的. 设置只存与默认不同的值, 没改过厂牌顺序的 (默认 manual, dmm, ja) 自动带上 `dmm`; 显式存了旧顺序的要手动加 (合入后看预演 `display_changes` 核对). 口径 (用户 12-12 定): 片商用英文名, 厂牌用日文名, 中文手动名优先; 系列、导演、演员不在此列. 没配置 r18dev 时整个功能不做事; 关闭 `enabled` 只是任务不做事, 已有的自动规则照常生效 (要某个写法保持原样用 `exclude`). 流程见 [task-system.md](task-system.md) `FACET_NAMES_SYNC`.

## `unmask` (Hot)

`enabled` (默认开, 刮削时还原打码字词)、`lexicon_auto` (默认开; 没有来源明文时, 词表唯一 / 上下文 / 规则 / 同片证据选出的字作参考交大模型判, 不再直接填 [清单 A-32, Q406]; 关闭后同样交大模型判, 只是不把选出的字当推荐写进题面 [Q406]; 同片证据选出的字仍作参考)、`maker_masks` (默认开, 也还原片商自己的伏字)、`tags` (默认开, 补回来源站整词删掉的敏感类别; 官方来源与 r18dev 一家给了就补, 其它第三方收录站要有第二个来源, 只有一个收录站给的不补、记待审 [Q500])、`minor_words` (默认开; 涉及未成年的词 中学生、JK、ロリ 等照常按依据还原, 只有多种写法时进审核; 关闭后不论依据一律进审核、标题里保持打码)、`min_confidence` (fork, 默认 0.8, 0 到 1; 问大模型时填哪个按各候选的把握度与它定, 见 task-system.md「打码还原问大模型」; 与 `nfo_import.min_confidence` 分开)、`min_fill_confidence` (fork, 默认 0.2, 0 到 1; 没有候选达到 `min_confidence` 时最高分不低于它才填, 低于它进待审, 用户 12-31)、`fallback_model` (fork, 默认 `claude-sonnet-5-5`; 打码还原裁决这次没给出可用答复 (拒答或内容审核拦截、超时、过载、服务端错误、接口返回错误、型号不可用、CLI 出错、答复不是约定 JSON、少答或空答) 时改问一次的备用型号, 额度到顶、限流、连不上、登录或密钥被拒、请求过大、本机无法运行 claude 时不换, 留空不用; `nfo_import.task_models.unmask.fallback_model` 设过的以它为准, 走接口且主用不是 Claude 型号时不套用)、`tag_exclude_sources` (默认空; 补回被删的类别时不采信这些来源, 只有它们给了的类别不再补, 用来按来源撤回). 都只影响之后刮削的影片, 属来历的 `aggregate` 步骤. 判定见 [task-system.md](task-system.md) 字段级多源聚合.

## `video_info` (Hot)

`probe_concurrency` (默认 2, 1 到 8, 「补读视频信息」同时读的文件数)、`duration_tolerance_percent` (默认 10, 0 到 100, 占标称片长的百分比)、`duration_tolerance_minutes` (默认 5, 0 到 600). 片长容差取两者算出的较大值; 保存后后台按新值重判已有的「片长不符」审核. (fork) `edition_tolerance_percent` (默认 5) 与 `edition_tolerance_minutes` (默认 3) 是判版次的容差 (文件实测片长对来源片长, 取较大者): 引擎判版次与「版次待定」冲突待审共用, 保存后对之后的刮削与重算生效, 不主动重判. 口径与触发时机见 [task-system.md](task-system.md) 片长核对.

## `trash` (Hot)

`retention_days` 与 `max_gb` 决定库回收目录里删除内容的保留期和容量. (fork) 数据页手动清空另有两个时限, 执行时现读: `clear_list_timeout_seconds` (默认 30, 1 ~ 600; 先列一遍目录超过就不清) 与 `clear_entry_timeout_seconds` (默认 600, 1 ~ 86400; 这么久没有任何进展就停下, 请求返回; 库锁等删除线程真正结束才放开).

## `sources` (Hot)

第一层来源库 (`sources.db` + `raw-pages.db`) 的保留期清理 (规则与回收包格式见 `sources/purge.py` 模块说明). 三项设置 (设置页「来源库」一节, 用户 2026-12-12 定): `retention_days` (默认 183 (旧默认 6 个月的换算), 范围 1 ~ 3650 天; 旧键 `retention_months` 加载时由 `SourcesConfig` 的 before 校验器换算成天, 一个月按 30.4375 天四舍五入, 新旧键同时在时以新键为准); `purge_scope` (单选, 默认 `superseded_only` 只清被新版本取代、取代时间超过保留期的旧快照; `all` 连超期没再出现 (最后一次观测早于保留期) 的当前快照也清, 预览与确认框有明显警告; 两种范围下 `superseded_by = 0` 的行 (回填来的、该站该片仅有的最新一份) 与第二层还在引用的快照都永不清; 当前快照只在 `all` 范围下才可能被清, `resource_fetches` 同理按网址: 每个网址最新一条永不清, 其余被取代且过了保留期的旧行进回收包); `auto_purge` (默认关; 与范围 `all` 同时开着时每天会自动清掉超期的当前版本, 不经预览和确认, 设置说明里写明了, 设置页没有按字段的警告机制所以没加警告) 开了每天最多自动清一次 (复用 `TrashJanitor` 循环), 关着只在「数据」页手动清, 自动与手动用同一份范围和天数. 预览返回 `retention_days`, 真清必须带回它, `purge_log` 新行记 `retention_days` (表结构 v7 补列; 旧行的 `retention_months` 原样保留, 还原 / 到期写的 `restore` / `expire` 行把两列都从原行抄过去; 回收包的 manifest 不记保留期, 所以旧包不受影响). 无论哪种范围: 第二层 (`lineage.db`) 当前行引用的快照不清, lineage 读不到整次中止, 测试模式开着不清. 被清的内容先打进数据目录 `archive/` 的回收包, `trash.retention_days` 天内可还原, 到期由 janitor 删包. 改动即时生效 (不重建 worker).

(fork) `sources.miss_page_retention_days` (默认 30, 0 ~ 3650): 「搜不到」时存下的搜索页正文单独的保留期. 超过它、且同一对象同一站之后又有用同一个网址取到页面的「搜不到」的, 才清 (最新的一份永不清; 只删页面记录和无人引用的原文, `fetch_attempts` 行不改). 不为 0 时 `TrashJanitor` 每天自动清一次, 与 `auto_purge` 无关 (`purge_log.scope = miss_pages`, 先打回收包, 测试模式下安静跳过), 手动清理的预览与执行也按这个天数算这一类 (这些页面记录的 id 进 `ids_digest`). 0 = 不单独设, 跟 `retention_days` 走, 也不单独自动清. 只算搜索页 (网址是搜索 / 查询接口) 的页面记录, 详情页不动; 从回收包还原回来的在保留期内不再清. 共用的正文认页面记录: 最后一条引用它的页面记录清掉时才删 (`fetch_attempts.page_shas` 本身不算引用). 删掉的行与原文空出的页由 SQLite 复用, `raw-pages.db` 文件本身不会变小.

## `test_mode` (Hot)

`enabled` 的默认值读环境变量 `AMANE_DEV` (`default_factory`), 显式配置优先. runtime 启动与每次 rebuild 都按它设置账本的 active; 语义见 [task-system.md](task-system.md) 测试模式.

## `completeness` (Hot)

`required` 是「必需」的信息项列表 (`CompletenessItem`, 去重保序), 默认标题、简介、发售日、片长、制作商、演员、分类标签、封面、海报. 片库的「缺必需项」「来源没有」筛选、卡片标记与自动联网补查 (可补项只在 `scraping.online_backfill` 开着 (默认关) 或发起了补问时查) ([lineage.md](lineage.md)) 按它算; 它是列表字段, PATCH 整条替换不会丢别的设置.

## `feature_tags` (Hot)

某项功能按名称占用的用户标签, 当前只有 `favorite` (影片与演员收藏共用同一条标签). 名称去首尾空白后必须非空: 空名解析不出标签, 也不能表达「关闭」.

改名只是换锚点: 既不重命名既有标签, 也不迁移已挂载的条目, 之后的操作落在新名上; 收藏态同样按当前名称判定, 旧名上的标记随即显示为未收藏. 端点每次调用现解析名称 (`api/support/feature_tags.py`), 因此不存在客户端缓存旧名的窗口.

该标签就是一条普通用户标签, 分类页对它的改名 / 删除 / 合并全部照常生效, 不是缺陷也不设护栏: 上面这条「改名即换锚点」的语义对这两种入口一致. 直接改名会让既有收藏显示为未收藏, 删除或合并则连挂载一并消失 — 需要保留收藏时用配置改名, 不要动标签本身.

## `watermark` (Hot)

只在 ORGANIZE 落盘封面时绘制 (「更新文件标记」同口径), 不修改 Resource; `targets` (`poster` / `thumb` 的列表, 默认只含 `poster`, 旧配置缺此项取默认) 决定打在哪些图上, 判据是「总开关开着且图在 `targets` 里」(整理放图器 `_stamps_target` 与「更新文件标记」各自判断, 配置类不提供方法): 不在其中的图写干净的源图, 「更新文件标记」会把库里旧的带角标图重做成干净图; fanart 从不打角标, 无旧 fanart 时仅当水印总开关关着才用库里的 thumb 补 fanart (库里的 thumb 可能是旧版本打过角标的, 不看 targets); 片库 CSS overlay 不读 `enabled`. 角标高度 = 图高 × `scale` (不按宽、不按 PNG 原图像素); `corners` 是 `x-frozen-keys` 五类到四角的映射 (取值 `none` 表示该类不加角标, 其余类不受影响), 同角按中字 / 无码 / 破解 / 流出 / 分辨率向内叠. PNG 覆盖仍是 `{data_dir}/watermarks/{stem}.png`; `480p` / `720p` 在同一目录层内回退别名 `sd` / `hd`.

## `backup` (Hot, fork)

数据库备份: (fork) 现在只增不删 (`auto_cleanup` 默认关且不在界面上, 手动清理也不做; 打开它之后下面的保留项才起作用, 它们同样不在界面上). `enabled` (每日备份的开关, 默认开; 关着时自动清理也跳过)、`keep_last` (默认 3)、`keep_days` (4)、`keep_weeks` (3)、`max_total_gb` (20, 0 = 不限; 不含回收文件夹)、`over_keep_days` (2) 与 `over_keep_weeks` (1): 超上限要减主库时不删的每日、每周备份份数. 主库以外的库另有两项 (界面可改): `daily_other_max_gb` (默认 0 = 关; 大于 0 时主库以外不超过这么大的库也每天备份, 每天新增约等于这些库大小之和, 设 2 时大约 1~4 GB)、`daily_other_keep` (默认 0 = 不删; 设 N 时每个库只留最近 N 份每日备份, 更早的直接删, 不碰主库与升级前备份; 自动清理开着时不由它删). 升级结构前的备份不受这两项影响, 一直做. 各项含义与取值范围见 `config/manager.py::BackupConfig`, 规则见 [database.md](database.md). 执行时现读, 改设置不需要 rebuild.

## 大模型备用型号与按任务覆盖 (Hot, fork)

主用型号拒答或出错时改用备用型号 (结果记在哪见 [data-model.md](data-model.md)「大模型裁决库与备用型号记录」). `nfo_import` 这一组是后台任务 (裁决、打码还原、查重、分类、系列种类) 的统一默认, `llm` 管翻译; 助理 (`agent`) 没有备用型号.

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `nfo_import.fallback_model` | `auto` | 备用型号. `auto` = 主用那一档的上一版 (主用不是 Claude 型号时等于不用备用); 空串 = 不用备用; 也可写具体型号或 `claude-<档>-previous`. 与主用写得一样时不换 (设置照常保存, 设置页提示) |
| `nfo_import.fallback_skip_minutes` | 30 | 0 ~ 1440. 主用型号不存在 / 下线后, 这么多分钟内直接用备用 |
| `nfo_import.task_models` | 空 | 按任务覆盖, 键只许 `config/manager.py::LlmTask` (`fields` / `unmask` / `review_suggest` / `facet_dedup` / `genre` / `series_kind`), 未知键 PATCH 422、从磁盘读时剔除. 值为 `TaskModel`: `provider` (缺省 = 跟随统一)、`model` (空 = 跟随统一)、`fallback_model` (缺省 = 跟随统一, 空串 = 这项不用备用, 其余同上). API 地址与密钥只有统一那一份. PATCH 按任务键合并, 删掉一项给 `null` |
| `llm.fallback_model` | `auto` | 翻译的备用型号, 与 `llm.model` 同一服务地址与密钥, `english_model` 出问题时也按它; 取值同 `nfo_import.fallback_model` |
| `llm.provider` | `api` | 翻译走接口 (本机模型) 还是 Claude 订阅 (`claude_cli`, 清单 A-03); 订阅方式用 `llm.cli_model` 与 `nfo_import.cli_*`, 改了不整体重译. 别处判「翻译可用」仍看 `llm.api_key` 非空 |
| `llm.cli_model` | `claude-sonnet-latest` | `llm.provider = claude_cli` 时的型号; `llm.english_model` 此时不用 |
| `llm.provider` | `api` | 翻译走接口 (本机模型) 还是 Claude 订阅 (`claude_cli`, 清单 A-03); 订阅方式用 `llm.cli_model` 与 `nfo_import.cli_*`, 改了不整体重译. 别处判「翻译可用」仍看 `llm.api_key` 非空 |
| `llm.cli_model` | `claude-sonnet-latest` | `llm.provider = claude_cli` 时的型号; `llm.english_model` 此时不用 |
| `llm.refusal_english_max_chars` | 480 | 80 ~ 5000. 开头像拒答的英文答复, 不超过这么多字符且不超过 4 句才认作拒答; 超过它的真英文拒答会被当成译文写入; 调高会把更长的正常英文也当成拒答; 改值立刻影响已存译文的判定 |
| `llm.check_min_lost_number` | 3 | (fork) 原文里不小于它的数 (年份除外) 在译文里没了: 译文照用, 排队重译 |
| `llm.check_min_invented_number` | 10 | (fork) 译文里不小于它、原文推不出的阿拉伯数字: 译文不采用 |
| `llm.check_min_hiragana_alias` | 4 | (fork) 演员的全平假名别名至少这么长才要求译文原样保留; 来源署名用这个值减 1 (至少 2) |

这些字段都不进刮削来历的指纹 (`observability/provenance.py`), 改了不会让片子显示「设置已更改」. 旧配置文件没有这些键时取默认值; 默认值不写盘, 用户已存的值 (含固定型号) 不被默认值覆盖.

设置页: 备用型号在「账号与密钥」的两块大模型接口里, 各项任务与跳过分钟数在「AI › 审核与裁决」.

## 本批新增设置 (fork)

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `scraping.site_config.<站>.api_user` | 空 | stash-box 来源 (javstash / stashdb) 的站点用户名, 写入 User-Agent (站点规则); 与 `api_token` 一样标 `x-secret`, 缺任一项不发请求. 设置页只对这两站显示 `api_token` 与 `api_user` (`config/manager.py::_SITES_WITH_API_TOKEN` / `_SITES_WITH_API_USER`, 经 `x-visible-keys`, 前端无需另加代码) |
| `actor_scraping.defer_slow_sites` | 开 | 演员刮削里 javdb 限速排队超上限就先放一边, 排补抓任务 |
| `actor_scraping.defer_max_wait_seconds` | 20 | 上面的排队上限 (秒) |
| `actor_scraping.cache_max_age_days` | 30 | 演员刮削按站复用库里快照 (`use_cache` 含 `metadata`) 的最长天数 (用户 12-16 定): 快照超过它就只对这个站重新请求 (请求不到仍退回旧快照并标 `_stale`), 没超过就复用. 快照时间: 第一层 `sources.db` 当前快照的 `snapshots.fetched_at` 优先, 没有取 `raw[站].fetched_at`, 都没有按过期. 0 = 不看时间. 它也是演员「没有」的期限和启动补排的间隔, 0 时这两项按 30 天. 已带失败 / 身份标记的快照仍按原规则 (`retry_decision`) 处理, 与它无关. 与 `scraping.minnano_film_page_reuse_days` 是两件事: 本项管演员刮削是否重抓某站快照; 后者管影片来源 `minnano_film` 能不能拿库里已留存的 minnano 演员页原文当「这位演员没有这部片」的依据, 只读已有页面、不触发演员刮削, 两者默认都是 30 天但各管各的 (演员快照过期重抓后, 留存页的观测时刻随之更新, 后者自然跟着新). 离线重算身份 (`ActorScrapePayload.offline`) 完全不联网, 也不看这个设置 |
| `actor_scraping.repost_gap_days` | 200 | 定演员现名时认「重新上架」(1 ~ 3650): 同一番号、片名对得上的作品, 别的来源 (片库、系列目录、总集编来源库、身份核对已采用的资料页作品表) 的发行日期早这么多天以上时, 按最早日期算使用时间 (`aggregate/reissue_works.py::first_released`). 现读, 改动即时生效; 已写进演员档案的现名要重跑演员刮削或查重才更新 |
| `actor_scraping.name_period_gap_days` | 365 | 定演员现名时 (1 ~ 3650): 同一名字相邻两部单人作品相隔这么多天以内算连续在用, 更久之后又署上的另算一段; 不同名字的时间段有交集即重叠, 不改名、进待审 (`aggregate/latest_stage_name.py::name_usage`). 现读, 改动即时生效; 已写进演员档案的现名要重跑演员刮削或查重才更新 |
| `actor_scraping.identity_short_name_min_films` | 2 | 库里她的影片少于这么多部时, 短名零重合页面不按生日身高冲突判别人或待审 |
| `actor_scraping.identity_birth_year_conflict` | 1 | 页面生日年份与两个以上独立来源一致的年份差到这么多年算冲突 (1 ~ 20): 用于零重合的短名页与罗马字主名页 (`aggregate/actor_identity.py::_body_contradiction`). 改动对之后的刮削 / 重算生效 |
| `actor_scraping.identity_height_conflict_cm` | 4 | 同上, 身高差到这么多厘米算冲突 (1 ~ 30) |
| `actor_scraping.identity_name_link_min` | 2 | 页面上展示名以外的名字与展示名的联系够这么多处才照用 (1 ~ 20; `aggregate/actor_identity.py::_apply_name_links`). 改动对之后的刮削 / 重算生效 |
| `actor_scraping.off_era_before_days` | 365 | 单一来源署名: 本片比她已知最早作品早这么多天以上算年代对不上 (`aggregate/single_source.py::off_era`). 现读 |
| `actor_scraping.off_era_after_days` | 1825 | 同上, 比已知最晚作品晚这么多天以上. 现读 |
| `actor_scraping.overview_min_sentences` | 3 | minnano 简介没有经历句时, 成句 (句号结尾) 不到这么多算不成介绍 (`aggregate/actor_overview_pick.py`). 现读 |
| `actor_scraping.overview_paragraph_chars` | 80 | 简介达到这么多字算有成段内容. 现读 |
| `actor_scraping.recut_prefix_ratio` | 0.9 | 认再版: 同前缀查得明的收录关系这么大比例是切自旧作时按再版算 (`aggregate/reissue_works.py`). 现读 |
| `actor_scraping.recut_prefix_min_samples` | 5 | 上一项的最少例数. 现读 |
| `actor_scraping.reissue_prefix_ratio` | 0.5 | 认再版: 同前缀认出的再版占这么大比例时整个前缀不作依据. 现读 |
| `actor_scraping.reissue_prefix_min_works` | 10 | 上一项的最少再版部数. 现读 |
| `scraping.series_near_min_chars` | 12 | 判系列名是不是片名改了几个字时的最少字数 (`aggregate/series_gate.py`). 现读 |
| `scraping.series_near_share` | 0.75 | 系列名按顺序出现在某个片名里的比例达到它就判成片名. 现读 |
| `actor_scraping.retry_exhausted_days` | 7 | 演员某个站请求一直失败时 (1 ~ 365): 按 1 / 6 小时密排的次数用完后, 每隔这么多天再排一次 (`handlers/actor_retry.py`). 现读, 改动即时生效 |
| `actor_scraping.misfiled_merge_min_films` | 2 | 撤回靠错挂的片做成的自动合并 (1 ~ 100): 合并依据的重合作品里来源署着被并那一位的不到这么多部才算依据不成立 (`db/repos/actor_unmerge.py::misfiled_merges`). 改动对之后的演员刮削生效 |
| `actor_scraping.costar_oldest_margin_days` | 31 | 核对共演时 (0 ~ 3650), 本片发行日比演员作品表里最早的作品还早这么多天以上, 表里的同番号不算本片 (只对按时间分页的站, `db/repos/costars.py::_all_listed_later`). 改动对之后的刮削与共演重审生效 |
| `actor_scraping.withdraw_untrusted` | 开 | 不可信来源站的别名 / 字段不写入演员 |
| `actor_scraping.fill_only_mode` | `on_demand` | 只填空来源 avwiki_perfect (与 sougouwiki 同在 seesaawiki.jp, 主机门串行) 先不请求; 其它站和库里合起来生日 / 身高 / 三围 / 罩杯仍有空、其它站取值矛盾 (生日不同、数值差超容差)、某个字段只有一个独立来源给值 (交叉核对)、手动重刮 (`ask_javdb`) 或补抓任务时才请求; 旧快照照常参与. `always` = 每次请求 (`handlers/actor_fill_gate.py`) |
| `actor_scraping.javdb_mode` | `on_demand` | javdb 只在其它站没命中 / 缺头像 (gfriends、minnano、avbase 都没给) / 用户手动重刮 (`ask_javdb`) / 补抓任务时请求; `always` = 每次请求. 启动时撤掉队列里不满足前两条的补抓任务 (`handlers/actor_javdb_gate.py`). 另有空闲补抓 (受缺项补问开关 `scraping.online_backfill` 管, 关掉后排着的也不发请求): 开关开着、没有正常优先级 (不低于 -1) 的刮削在排队或运行时, 每 10 分钟给缺 javdb / avwiki_perfect 快照的演员排只问这些站的刮削 (优先级 -4, 在途最多 20 条, javdb 每小时预算最多用一半, 每位演员每站只排一次, 答过「没有」与在失败重试里的不排; `actor_site_backfill.queue_actor_idle_backfill`) |
| `scraping.poster_min_height` | 400 | 海报候选低于此高度不当首选, pics 预览缩略图丢弃, 封面放宽比例后可裁切; 0 = 旧行为 (`media/poster_pick.py`) |
| `scraping.poster_prefer_hires` | 开 | 当选的来源海报 (不是裁切出的) 高度不到 1000 时, 多试一张没试过的 DMM aws ps; 它的高度 >= 当选者 1.5 倍、是竖版正面、过得了宽高比取舍才换; 与 `poster_min_height` 无关 (`media/poster_pick.py::hires_upgrade`) |
| `scraping.placeholder_auto` | 开 | 占位图自动规则 (按数据校准图源、同片别站比封面、同一网址多个番号共用); 裁决留 `by`, `POST /api/placeholders/auto-undo` 按规则撤销 (`media/placeholder_auto.py`) |
| `worker.fair_share` / `worker.fair_share_slots` | 开 / 2 | 工作位公平分配 (`scheduler/worker.py::_claim`): 优先级高于 0 的排队任务 (交互 / 管理任务) 照旧最先; 其余每种有排队任务的类型在跑个数不足 `fair_share_slots` 时先取它 (类型之间仍按优先级、创建时间), 再回到全局按优先级. 类型上限、`held_types`、互斥组、暂停照常生效; 关闭 = 严格按优先级 |
| `worker.library_io_timeout_seconds` | 30 | (fork) 片库读写多久没有进展算盘没有响应 (秒, 1 ~ 600; `concurrency/stall.py`): 只读查询超时放下, 任务失败或推迟; 写盘不放下, 接着等并发 `library_io_stuck` 告警, 同一个库不起新的写任务. 现读, 改动即时生效 |
| `worker.interactive_priority` | 10 | 用户手动提交的交互任务 (一次不超过 3 个) 入队优先级; 0 = 关闭; 只在路由入队处生效, 认领逻辑不变 (`scheduler/interactive.py`) |
| `performer_flag.av_somurie_min_kept_ratio` | 0.5 | av-somurie 同步的缩水门槛 (0 ~ 1): 这次解析出的演员分类数少于库里现有的这个比例时整个来源不做; 全量对账重新见到的已登记出处少于这个比例时不标移除. 0 = 只挡一个都没拿到 (`performer_flag/sync.py`). 同步任务开跑时现读 |
| `reviews.rejudge_frozen_scope` | 开 | 重审预估时冻结判过的行 (`review_rejudge_previews`, 保留 24 小时), 执行按行核对, 变动的行只跳过 (`reviews/rejudge/frozen.py`) |
| `scraping.costar_gap_narrow` | 开 | 共演缺口只问完整名单站, 两站一致即停 |
| `scraping.rescue_auto_retry` | 开 | 站点恢复后自动补抓兜底失败行 |
| `scraping.avwiki_alt_slug` | 开 | AV-wiki (av-wiki.net) 兜底来源网址第一种写法 `/ipx-193/` 打不开 / 页面不存在时再试 FANZA 品番写法 `/ipx00193/` (多一次请求, 页面品番核对不变; 不用站内搜索) |
| `scraping.rescue_resolve_filled` | 开 | 兜底失败行想补的字段都已有值时自动结案 (`resolved_by=filled_elsewhere`, 不含 `costar_only` 行); 启动与每次刮削写库后跑; 撤销 `POST /api/maintenance/rescue-filled/revert` |
| `scraping.rescue_fault_threshold` | 3 | 连续失败几次判站点故障 |
| `scraping.rescue_retry_max` | 2 | 每行自动补抓上限 |
| `scraping.rescue_retry_batch` | 200 | 每次恢复最多补抓部数 |

**启动间隔** (`worker.start_interval`, (fork) 默认 2 秒, 0 关闭, 0~60): 认领并启动一个任务后等这么久再认领下一个, 离线刮削除外. 只错开任务启动, 不代替各站的请求限速. xslist 的站点默认间隔为 `rate_limit=0.34` (约 3 秒一次).

**质询记忆重探** (`network.browser.challenge_reprobe_minutes`, 默认 10, 0 关闭): `use_browser=auto` 的来源被 Cloudflare 质询挡住后记 12 小时改走 solver; 一时的质询 (限速 / 出口 / 指纹) 会让整段时间每个请求都白走 solver. 开着时记忆期间每隔这么多分钟放一个请求直连试探, 通了 (或 404 这类站点正常应答) 忘掉记忆, 又被拦照常转 solver 并续记; solver 手里有可复用的 clearance 时 (`BrowserPool.has_clearance`) 不探. Cloudflare 凭证复用本身是 `network.browser.solver_reuse_clearance` (默认开, 直连复用 solver 的 cf_clearance + UA, 被拦才回退); 出口须与 solver 一致, 12-16 实测这个服务和本机直连是同一个公网 IP, 按直连复用 (`solver_reuse_proxy` 留空).

**坏图换候选的重试间隔** (`scraping.image_fallback_retry_days`, 默认 30, 1~3650): 在用的图坏了、排过「只重做图片」的任务后, 同一组网址在这么多天内不重排; 过期还没换成就再排 (见 [task-system.md](task-system.md)「刮削期资源物化」).

**javten 连接方式** 同 javlibrary. 已保存的 `site_config.javten.browser_backend` 与旧默认 `[solver]` 完全一样的, 加载时去掉; 之后用户自己再选「只用 solver」, 保存时记 `scraping.javten_solver_only_kept`, 不再去掉.

**失败暂停** (`network.browser.failure_pause_threshold` 默认 5、`failure_pause_minutes` 默认 30, 任一为 0 关闭, Q229; 翻倍的上限 `failure_pause_max_minutes` 默认 60, 起始值更大时一直按起始值): 同一来源经浏览器 / solver 连续 N 次全部后端都没取到可用页面 (每次要等前面几步各自失败或超时) 就暂停该来源 M 分钟: 暂停期间取页直接失败 (`BrowserPool.get_page` 返回挑战未解决, 不发请求), 影片照常记进兜底站失败表 (`rescue_failures`), 站点恢复后按 `scraping.rescue_auto_retry` 自动补抓 (暂停期间记下的 `browser_paused` 行没动站点健康, 不走「故障恢复」: 该站下一次有答复 = 暂停解除时, 单独为这些行排补抓, 已排未跑的不重复排). 到期放一个请求试探, 通了解除, 又失败则暂停时间翻倍, 最长 60 分钟 (默认即 30、60、60…; `failure_pause_minutes` 设得超过 60 时一直按它). 被暂停挡掉的请求不算失败: 影片兜底站的失败行由退避补抓重排、次数退回; 演员站记进 `actor_site_retries` (0 次), 由演员重试调度在暂停过后排上. `needs_browser` 的来源 (javlibrary) 一直走浏览器, 不属于 `challenge_reprobe_minutes` 的 auto 重探范围, 靠本机制止损. 暂停状态随浏览器池存活, 改动任一浏览器设置会重建池并清掉暂停.

**角落小窗过盾** (`network.browser.corner_window.*`, 默认对 javlibrary、javten 与 xslist 开, 只在 Windows 上生效; 已保存的名单里有 javlibrary 时升级并入 javten 一次, 名单与旧默认 `[javlibrary, javten]` 一字不差时升级并入 xslist 一次, 改过的名单不动 (设置页在这一栏下提示可自己加), `sites_seen` 记见过的默认项, 删掉的不加回; 声明 `solver_only` 的来源只走过盾服务, 列进 `sites` 也不开窗): JavLibrary 的验证在远程由人完成 (用户 12-25 23:31), 凭证与有界面浏览器的指纹绑定. `BrowserPool` 在后端链之前先走 `net/corner_window.py`: 该来源有凭证 (cf_clearance + 浏览器 UA + cookie) 就用 curl_cffi 同族 TLS 指纹直连取页; 没有或被拒 (403 / 503 / 挑战页) 时, 链里有 solver 且配了地址就先让 solver 过盾 (solver 自己的 clearance 复用照旧). 用户 01-01: 「就是走远端。然后远端连不上了之后，本机这边才会去跳，然后要确认了才会打开小窗」. 只有远端 solver 服务连不上 (连接失败、传输超时、网关 502 / 503 / 504 且不是 solver 的应答) 才转本机小窗; 服务连得上时, 没过盾、它自己回报超时、目标站连不上都不开窗、不换本机引擎, 按失败交回排队 (计入失败暂停, 影片记进兜底站失败表). 每次都先试 solver, 没有跳过期; 同来源一次只让一个请求先试, 其余排队 (记入排队时间), 轮到时先看小窗凭证. 还没做: 定时试远端、自动切回、界面标明走哪边. 本机开不了窗 (非 Windows、没装 camoufox) 时不先试 solver, 照用户设的后端顺序走. 兜底阶段每站限时 180 秒, solver 预试 (`browser.timeout` + 10 秒) 与开窗 (`timeout_seconds`) 共用它, 两者之和宜小于约 170 秒.

**开窗前先问** (`corner_window.confirm`, 默认开): 后台任务要开窗时不直接开, 记下该来源「等你确认」并在告警栏登记 `corner_window_required` (横幅, `params.site`), 这次按推迟返回 (`browser_paused`, 没发请求, 影片记进兜底站失败表稍后补抓, 没人点横幅时任务照常往下走; 在横幅上过了验证后, 这些行马上排补抓 (`rescue_auto_retry` 开着时); 日志 `corner window awaiting confirmation`, `code=corner_awaiting_confirm`, 每来源只记一次). 横幅上的「打开验证窗口」调 `POST /api/config/sites/{site}/corner-window/open`: 不看冷却和「在用电脑」马上开窗 (登录窗口开着时仍推迟), 开等确认时记下的网址, 过了或超时才返回 `{site, passed, code}`; 不归小窗管、没启用或本机开不了窗时 409 `corner_window_unavailable`. 用户主动发起的检查 (`pause_bypass`: 测试登录、连接测试) 照常直接开窗. 小窗过了验证或 solver 过了都清掉横幅. 关掉 `confirm` = 需要时直接开窗. 开窗是在主屏工作区角落 (`anchor`, `width` x `height`) 开一个有窗口的 camoufox (与「登录窗口」同一份 `browser-profiles/<站>`, 守护用 `SWP_NOACTIVATE` / `SW_SHOWNOACTIVATE` 不激活地放角落, 全程不挪屏外), 等验证完成 (用户 12-18 14:34: 「我手动点的，你可以重复使用那个登录的凭据」), 存凭证、关窗, 并把窗口位置记录恢复成登录窗口用的 1280x800. 每来源一把锁, 同一时刻最多一个窗; 失败后 2 分钟、上次开窗后 1 分钟内不再开窗. 错误码 (失败消息以 `<码>:` 开头, 日志 `code` 字段同值): `corner_timeout` / `corner_launch_failed` / `corner_cooldown` 计入上面的失败暂停 (Q229); `corner_profile_busy` (登录窗口开着) / `corner_deferred_user_active` / `corner_deferred_locked` (`idle_minutes` 没到、全屏、锁屏) / `corner_awaiting_confirm` (等你确认) 是推迟, 失败消息固定为 `browser_paused` (没发请求, 不计失败暂停、不算站点故障, 影片记进兜底站失败表稍后补抓); `corner_unavailable` (非 Windows、没装 camoufox) 交回后端链. 凭证只在内存里. 复用的直连取页与 WebClient 共用按 host 的限速.

## 原来写死在模块里的数值 (Hot, fork, Q576)

默认值与原常数相同; 模块经 `amane/live_setting.py` 现读设置 (单独调用纯函数、没挂设置时用模块常数).

| 字段 | 默认 | 用途 |
| --- | --- | --- |
| `llm.retry_hold_streak` / `retry_hold_base_seconds` / `retry_hold_max_seconds` | 2 / 30 / 300 | 简介译文连续不合格时重译任务的退避 |
| `scraping.rescue_timeout_seconds` / `rescue_queue_max_seconds` | 180 / 1200 | 第三段取回限时与排队顺延上限 |
| `network.minnano_interval_seconds` / `minnano_total_multiple` | 6 / 4 | みんなのAV 每个 IP 间隔与整站倍数. 默认间隔是实测没被拦的频率 ([proxy-pool.md](proxy-pool.md)), 调快没核实; 4 倍是本项目取的值, 没核实 |
| `network.seesaawiki_interval_seconds` | 5 | seesaawiki.jp 每个 IP 间隔. 默认是实测没被拦的频率 ([proxy-pool.md](proxy-pool.md)), 调快没核实 |
| `network.archive_*` | 见设置页 | 网页存档的间隔、429 等待、排队、暂停、出口休息与换出口次数 |
| `cloud115.read_retry_waits` | `5,15,45,90,180,300` | 后台任务读 115 连不上时的重发等待 |
| `cloud115.repack_parallel` | 1 | 同时解压打包份数 |
| `forum.window_check_seconds` | 0.25 | 论坛浏览器窗口稳定在屏外后的检查间隔 |
| `forum.keepalive_hours` | 24 | 登录着超过这么多小时没用过论坛时开一次会员页续期; 0 = 不续 |
| `forum.keepalive_idle_minutes` | 10 | 续期只在离开电脑这么多分钟之后才做 |
| `forum.keepalive_retry_minutes` | 60 | 续期没成隔这么多分钟再试 |
| `actor_scraping.xslist_concurrent_actors` | 2 | 同时用 xslist 查询的演员任务数 |
| `series_shelf.min_films` | 2 | 系列启用门槛 (已启用的不因调高而停用; 调低后下次启动才生效, 只升不降) |

来源各自的主机门间隔 (avwiki、javdatabase、javtrailers、surugaya、av_league、dmm、wikidata) 不另设字段:
站点的 `rate_limit` (或 `network.rate_limits` 里该主机) 比默认快几倍, 间隔就缩短几倍 (`host_gate.site_interval`, Q577).
av_league、dmm (演员) 的门间隔与默认限速本来不是一个值, 同样跟着站点限速一起缩.
