# API 层

> 入口: `src/amane/api/routes/`. 契约在 `api/models/` (与 routes 对齐). 端点签名从源码或 `web/openapi.json` (`just generate` 产物) 读; 本文只写划分、约定与易回归点.
> 启动见 [architecture.md](architecture.md), 模型见 [data-model.md](data-model.md), 任务提交见 [task-system.md](task-system.md).

## 包布局

HTTP 宿主与 DI 在 `app.py` / `deps.py` / `middleware.py` / `spa.py`; `routes/` 按资源一个模块, `models/` 与 routes 同名, 辅助单元在 `support/` (`path_validation` 的 resolve / exists / is_dir 经由 `@in_thread`).

## 路由划分

全部挂载于 `/api` (`API_PREFIX`); `bootstrap` 自身不设前缀, 路由为 `/agent-guide`, 随全局前缀暴露. 新端点纳入对应资源模块; 全新资源则新建模块并在 `routes/__init__.py` 注册.

| 模块 | 前缀 | 职责 |
|------|------|------|
| `health` | `/` | 就绪探测 |
| `system` | `/system` | 桌面契约 / 重启 (无监督者 403) / 版本检查 |
| `libraries` | `/libraries` | 库 CRUD; create 可携首刷; 路径模板 schema |
| `webhooks` | `/webhooks` | CloudDrive 回调; 见 [watcher.md](watcher.md) |
| `feeds` | `/feeds` | 源 CRUD + 立即拉取 + 条目历史检索 / 批量操作 / 重刮削; 见 [feeds.md](feeds.md) |
| `media` | `/media` | MediaFile + 记录批量删除 + 按视频路径批量还原 NFO 备份 (不改数据库; (fork) 默认上一版, `version: original` 回最早那份, `batch/nfo-backups` 先查各是哪天的) |
| `nfo-reviews` | `/nfo-reviews` | 旧 NFO 导入的冲突判定记录; 人工选定取值与记录状态同一个写事务 (`resolve_nfo_review`, 手动写入加锁), 库开启自动整理时顺带入队 ORGANIZE. `POST /retry` 不重刮、把待审的字段冲突与身份审核重新交给大模型 (裁决器未启用或不可用返回 409), `GET /retry/status` 查进度, `POST /retry/cancel` 取消; 入口 `handlers/review_retry.py` |
| `series-folder-reviews` | `/series-folder-reviews` | 整理时因系列文件夹与系列不一致被拦下的文件; resolve 三种决定 (`keep_folder` / `accept_new` / `recheck`), 放行即入队 ORGANIZE, 处理前核对现状, 不符或仍不一致返回 409 |
| `duplicate-reviews` | `/duplicate-reviews` | 整理时因库里已有同番号同版本 (或内容明显不同) 文件被拦下的文件, 带 Amane 写的 NFO 摘要 (旧 NFO 不读) 与按实测时长的内容比对结果; resolve 四种决定 (`replace` / `keep_old` / `keep_both` / `different_films`), 前两者移入回收目录, 放行即入队 ORGANIZE, `different_films` 把被拦下的文件重新绑定同号的另一个条目并为两个文件入队 SCRAPE (`scrape_task_ids`); 与涉及库的整理 / 删除任务互斥, 处理前核对现状, 不符返回 409 |
| `identity-reviews` | `/identity-reviews` | 没能确认视频是不是刮到的这部片 (站与站认成不同片、片长不符) 而被整理处理器搁置的文件; resolve 的 `same` (确认同一部: 清待审, 库开自动整理时入队 ORGANIZE) 已处理返回 409; `rejudge` 把 `kind=nfo` 且 `resolution=confirmed` 的项转回待确认并排一次缓存重刮 (`rescrape_task_ids`, 不整理; 其余状态 409); 第二层 `decided_by` 由服务端按请求头判定 (请求体里的 `decided_by` 不采用), 因为 `same` 的人工确认会盖住差别在快照内的新判定; 「不是」无操作, 保持搁置, 手动改番号重刮; `differences` 里带 `context` 标记的项只供重试重建身份问题, 列表不返回; 带 `site` 的项来自站级身份核对 (`nfo` 为主群取值, `online` 为存疑站取值), 重试 = 提交一次只用缓存的重刮; `kind` 区分来源: `nfo` 是身份核对 (名字沿用旧值), `duration` 是一份副本的「片长不符」(`verdict = duration`, `reason` 为中文文案, `differences` 恰有一项 `runtime`: `nfo` 为标称分钟、`online` 为实际分钟, `file_duration` 为该副本总秒数), 同一个文件可以同时有两条, 片长不符不进重试; 确认片长不符时为整份副本里还没整理的文件补排自动整理 (`skip_organized`, 已整理过的执行时跳过; 已排队的不重复排; 回到拦下它的任务分组; 排出的整理任务仍过整理处理器里的门卡). 确认只管本条: 影片换了、或标称 / 实际与确认时不同, 片长不符重新转回待审 |
| `maintenance` | `/maintenance` | `POST /orphans {dry_run=true, kinds?}`: 找出没有影片引用、且用户没动过的标签 / 演员 / 导演 / 制作商 / 发行商 / 系列 (判定见 data-model); dry_run 返回每类总数、前 200 条清单与因用户动过而保留的原因计数. `dry_run=false` 才删除, (fork) 删掉的条目可在修改记录里放回; 删除前还先用 SQLite 在线备份写到数据目录 `backups/amane.db.pre-migrate-orphans-<时间戳>.bak` (保留规则见 database.md, 备份失败不删 (残缺的备份文件一并删掉), 500; 数据用量页把该目录算作数据库备份), 队列里有任何排队 / 运行中的任务时 409; 响应带备份路径 |
| `facet-dedup-reviews` | `/facet-dedup-reviews` | 分类重名审核: 列表 (`status` 可重复、`kind`、分页)、`POST /{id}/merge` (`canonical` 为组内写法或自填新名, `names` 可选子集至少两个, `reorganize`)、`POST /{id}/reject`、`POST /{id}/undo`、(fork) `POST /manual-merge` (没有待审项时人工确认的合并, `reason` 必填, 留 `source=manual` 的已合并记录, 可撤销); 返回 `sync_task_ids` (提交的 NFO 同步任务). 缺失 404, 已处理 / 组内实体已变 / 非已合并不可撤销 / 合并后规则又被改过无法自动撤销 409 (带原因), 参数不合法 422 (含标签组里有 VR 固定写法而标准名不是它); 查重经 `POST /tasks` 的 `facet_dedup` |
| `provenance` | `/provenance` | 刮削来历 (口径见 [data-model.md](data-model.md) 刮削来历): `GET /summary` 返回当前代码版本、各步骤当前指纹, 以及每个步骤记录的指纹与当前不同、代码版本与当前不同、没有记录的影片数; `GET /stale?stage=&limit=&offset=` 列出该步骤指纹与当前不同的影片及改动的设置路径; `POST /redo` (body `stage` 与 `metadata_ids` / `all_stale` 二选一, 202) 只重做一个步骤, 返回派发数、已有任务数、没有可用文件数、影片缺失数与任务 id |
| `series-catalogs` | `/series-catalogs` | 系列补全: 按 DMM 系列的作品清单对照本地片库 (总览按缺片降序并列出未找到系列 ID 的系列、按本地系列取清单、标为已看; `/images/{番号}/{文件名}` 直出刷新时缓存到本地的封面与剧照, 作品条目带 `image_status` (`cached` / `not_found` / `failed` / `pending`) / `cover_local` / `still_urls`; 片库已有的作品另带 `metadata_id` / `library_cover_url`, 不给缓存图); 作品条目带种类字段 (`kind` / `kind_source` / `kind_of` / `kind_reason`), `by-series` 的 `include_hidden=false` 只返回正片 (计数不变), `GET /by-catalog/{id}` 按清单取详情 (无本地系列关联的清单也能进), `PUT /works/{id}/kind` 人工改种类 (记 `manual`, 空值撤销), `PUT /{id}/formats` / `PUT /{id}/sources` 记显示哪些画面形态 / 来源网站 (空值撤销, 计数按显示的); 刷新经 `POST /tasks` 的 `series_refresh`, 缺片刮削经 `POST /tasks/batch/submit` 的 `scrape` (只给 number) |
| `metadata` | `/metadata` | 番号条目 + 字段 merge / 条目 merge / crop / facet 筛选 / user-tag / batch / schema |
| `actors` | `/actors` | 演员浏览 (含用户标签筛选)、人物 PATCH / 锁、批量性别与批量清空、用户标签挂载; 单条刮削与单条清空已弃用; 身份治理经由 facets |
| `facets` | `/facets` | 分类目录与规则 (`GET /{kind}/unmapped` 列库里在用、认不出来的片商 / 发行商名, 原因: r18dev 没有对应 (`none`)、对应不唯一 (`multiple`)、显示名来自手动规则却属于别的牌子 (`manual_conflict`); 名字比对认不出来的再逐片按番号查 r18dev 的牌子, 按片也没结论时细分为 `not_in_r18` (这些片 r18dev 都没有)、`no_brand_in_r18` (r18dev 有片但没牌子编号)、`contested_in_library` (片指向的牌子的所有显示名写法都被别的 r18dev 牌子占着, 且争用牌子在库里也有, 不猜)、`split` (认到牌子的片已按片改 (片指向多个牌子, 或认到的片不够多不写名字级规则), 仍剩认不到的片)、`by_film_conflict` (已有按片规则的来源名又出现在库里、却有片指向别的牌子, 规则保留片不动)、`owner_mismatch` (名字本身属于某些 r18dev 牌子、片指向的牌子不在其中, 不猜), `none` / `multiple` 只在按片也没结论 (牌子被跳过、没有影片等) 时出现; 按片认得的名字不列; (fork) 另列该用英文名却只能保持日文的名字 (仅设置顺序里英文在日文前面的分类, 默认只有片商): `no_en_name` (r18dev 没给这个牌子英文名)、`en_name_taken` (英文名和别的牌子撞了), 这两种没有 `by_film`; 每项带 `by_film` 统计 (总片数、认到牌子、r18dev 没有、没牌子编号、各牌子片数、名字在 r18dev 里对应几个牌子 `name_brands`), 须先于 `/{facet_id}` 注册; 规则项带 `origin` 与 `evidence`); 片商 / 发行商 / 系列 / 演员 / 标签的改名与合并 (标签的 `reorganize` 无效) 带 `reorganize`, 并在 `facet_dedup.sync_nfo` 开启时提交 `NFO_FIELD_SYNC` |
| `tag-translations` | `/tag-translations` | 标签译名表: 列表 (`search` 匹配原文或译名、分页)、`PATCH /{id}` 改译名 (置手动; 库里用旧译名的标签改名或并入已有译名, 并在 `facet_dedup.sync_nfo` 开启时提交 `NFO_FIELD_SYNC`) |
| `comments` | `/comments` | 评论修改与删除; 新建经由 metadata |
| `task-groups` | `/task-groups` | 任务页的请求分组 (见 [task-system.md](task-system.md)): 列表 (`status` / `kind` 可重复、分页; 每行带完成 / 失败 / 进行中 / 排队计数、百分比、预计剩余、分阶段计数、`organize_waiting`)、`/overview` (全局刮削 / 整理 / 演员剩余)、`/{id}`、`/{id}/tasks` (`view` = `films` / `all`、`status`、`phase`、分页)、`POST /clear` (按任务清除已完成 / 已取消的, `include_failed` 时含失败; 返回清空 / 保留的组数、`deleted_tasks` 与按原因的跳过计数); 每行另带 `cancelled` 计数与 `awaiting_review` (被审核拦下的整理数); 独立前缀, 不与 `/tasks/{task_id}` 冲突 |
| `tasks` | `/tasks` | 队列 + `POST /batch`(操作既有) + `POST /batch/submit`(批量入队) + worker 暂停领队 (`GET /worker` 返回 `paused` 与 `held_types`; `POST /worker/pause|resume`; `POST /worker/hold|release` body `{types}` 改 `config.worker.held_types`, 落盘, 与 `PATCH /config` 等价) + 终态 `record` + 日志尾部 |
| `schedules` | `/schedules` | cron CRUD + trigger |
| `test-mode` | `/test-mode` | 测试模式状态 / 撤回 (202, 提交 `TEST_MODE_UNDO`, 只经此端点入队) / 确认 (清空记录与存放处, 持全部库锁) |
| `sources` | `/sources` | 第一层来源库: `POST /sources/purge {dry_run}` 保留期清理 (默认 `dry_run=true` 只预览, 不改数据不写包, 库文件不存在时给 0 且不建文件; 真清必须带预览的 `cutoff` / `scope` / `snapshots` / `retention_days` 等, 范围与天数取自 `sources` 设置 (fork: 「搜不到」的旧搜索页按 `miss_page_retention_days` 算), 后端按同一分界时刻重算, 对不上 409; 先打回收包校验无误才删; 测试模式 409, 第二层读不到 503 整次中止), `GET /sources/purges` 列回收包与状态 (available / restored / expired / missing) 与清理记录没登记的残留包 (只列不删), `POST /sources/duplicate-pages/preview` / `POST /sources/duplicate-pages/remove` 清重复页面记录 (见 [data-model.md](data-model.md) 第一层来源库的重复页面记录), `POST /sources/purges/{id}/restore` 一键还原 (行按原 id 插回, 冲突跳过并报告; 404 无记录 / 410 包不在 / 400 路径不合法 / 409 包校验失败或已还原 / 503), `POST /sources/backfill` (202, 请求体可选, 范围见 task-system.md; 必须带 `site_keys` 或 `all_sites=true`, 否则 422) 提交 `SOURCES_BACKFILL` (把 `metadata.raw` 与第 0 期归档补进来源库; 可取消、可重跑、幂等; 已有同类任务在排队或运行时 409), `POST /sources/pages-check` (202) 提交 `SOURCES_PAGES_CHECK`, `GET /sources/pages-check/{task_id}/items` 明细分页 (`category` / `site` / `page` / `page_size`, 翻页用任务结果的缓存, 不重跑核对), `POST /sources/pages-check/rescrape` (202, 返回 `task_id`) 按站补抓 (提交页面核对任务, 核对完排刮削; 类别须是可补抓的类, 否则 422; `limit` 默认 50、上限 500, 跳过已有排队 / 运行中刮削的番号, 站点账号停用或登录熔断 409); `POST /lineage/backfill` (202) 提交 `LINEAGE_BACKFILL`. 规则见 `sources/purge.py` 与 `sources/backfill.py` |
| `outputs` | `/outputs` | 第三层成果清单: `GET /outputs` 列清单行 (`metadata_id` / `media_file_id` / `library_id` / `kind` / `check_status` 过滤, `include_history` 含被取代的历史行, `present_only` 只列应有东西的当前行, 分页; 不含原文, `has_content` 标明有没有存), `GET /outputs/summary` (总条数、按动作 / 种类 / 库分布、`unrecorded` 没记进清单的累计次数与 `unrecorded_since_check` 上次核对以来的次数、核对状态计数、最近一次核对结果; 库文件不存在或清单未启用时给空 / 0, 不建文件), `POST /outputs/check` (202) 提交 `OUTPUTS_CHECK` (只读核对, 限速; 已有同类任务时 409; 清单未启用 503). 规则见 [outputs.md](outputs.md) |
| `data-usage` | `/data-usage` | 数据目录 / 日志目录 / 库内回收目录的占用与分级 (`app/data_usage/`); (fork) `GET /data-usage?part=` 只算一块 (`small` / `series_catalog` / `resources` / `task_logs`; 和 `include_libraries` 同传 422), 不传时各块同时算; (fork) `part=resources&previous=true` 有上一次的结果就直接给 (带 `measured_at`, 条目一律不可清; 只在内存里, 重启和清除后没有), 没有才统计, 页面用它在重新统计时先显示; 结束超过 10 分钟的任务日志目录大小记在内存里; 清除按条目 key, 含受保护项整批 422, 有任务执行时含资源类 / 工具 / 模型整批 409; (fork) 库回收目录与撤销记录的清除另带统计结果里那一条的 `snapshot` (`snapshots`: key -> 快照, 缺了整批 422), 只清快照里有且没变过的; 含资源类 / 工具 / 模型的清除期间 worker 不认领新任务 (`scheduler/claim_gate.py`, 不改用户的暂停), 资源删前重新核引用; 读网络盘用单独的线程, 超时放下 (清库回收目录超时放掉库锁); 资源经 `ResourceStore`, 库内回收目录经 `library/delete.py`, 译文与向量经各自 `clear()`, 其余只删 `data_dir` / `log_dir` 内的条目; 数据库备份的清除是「备份清理在后台执行」: 按保留规则把过期的移进回收文件夹 (`GET /data-usage/backups` 的 `trash` 列出放在哪、什么时候真删), 立即返回 `started`, 结果经 `/data-usage/backups/status` 查 ((fork) 这条只在 `backup.auto_cleanup` 打开时成立: 它默认关且不在界面上, 关着时备份只增不删, 清除直接回 `failed`); (fork) `POST /data-usage/backups/confirm-preview` 与 `/confirm` 确认某次内容变少 (409: `changed` / `busy`) |
| `config` | `/config` | HotSettings + schema |
| `dependencies` (fork) | `/dependencies` | 外部程序的状态、检查新版、更新与启停 (202, 进度见列表的 `operation`; 正在使用时 409)、日志; 见 [dependencies.md](dependencies.md) |
| `plugins` | `/plugins` | 插件目录、安装 / 卸载 / 热扫描、配置 schema 与启用状态 |
| `network` | `/network` | 刮削来源连通性探测 / 浏览器后端可用性 |
| `playback` | `/playback` | 播放源列表与码流 |
| `files` | `/files` | 目录浏览; 契约见下 |
| `resources` | `/resources` | 本地资源 + `GET /proxy` |
| `semantic` | `/semantic` | 语义检索的轻量状态 (`GET /status`)、手册诊断 (`GET /diagnostics`) 与手动释放内存索引; 查询并入 `/metadata` 的 `semantic_query`. 索引走 `SEMANTIC_INDEX` 任务, 性能测试走 `SEMANTIC_BENCHMARK` 任务 |
| `agent` | `/agent` | 会话 CRUD / 标题 / trace / AG-UI; 见 [agent.md](agent.md) |
| `saved-queries` | `/saved-queries` | 查询预设 CRUD / 结果 / 批量; 见 [agent.md](agent.md) |
| `tools` | `/tools` | 外部智能体的工具索引、单工具入参与派发; 见 [agent.md](agent.md)「外部接入」 |
| `bootstrap` | `/agent-guide` | 免鉴权的接入引导, 固定文本; 豁免见 `middleware.py::_TOKEN_EXEMPT` |
| `ws` | `/ws` | EventBus 广播 |
| `forum` (fork) | `/forum` | 论坛下载: 登录窗口、状态、手动触发、追踪、链接清单与二维码图片 |
| `genres` (fork) | `/genres` | JavLibrary 类别表: 显示名、待审映射、修改记录与撤回; 改名只改库 |
| `javlibrary_sync` (fork) | `/javlibrary-sync` | JavLibrary 状态同步: 差异与决定、决定历史、读 Emby 播放记录、想要清单 |
| `legacy_cleanup` (fork) | `/libraries` | 清除旧文件的预览; 执行经任务 |
| `lineage` (fork) | `/lineage` | 来源追溯 (第二层): 查库值来自哪个站、重刮可疑站、规则变更与缺数据清单 |
| `llm_service` (fork) | `/llm/service` | 本机翻译服务的状态、启停与日志 |
| `localized_names` (fork) | `/localized-names` | 名称中文版: 查看、手动改、排生成任务、覆盖率 |
| `online_backfill` (fork) | `/online-backfill` | 缺项补问的进度与手动重试 |
| `operation_log` (fork) | `/operation-log` | 写请求总记录 (只读) |
| `performer_flag` (fork) | `/performer-flag` | 演员标记名单的手动同步与状态 |
| `pinned_urls` (fork) | `/metadata` | 按指定网址刮削: 查看、指定、取消某站的详情页网址 |
| `placeholders` (fork) | `/placeholders` | 占位图待审清单、用户裁决、已存资源扫描 |
| `poster_audit` (fork) | `/images` | 海报体检清单 |
| `proxy_exits` (fork) | `/network/exits` | 代理池出口与限速桶的实时状态 |
| `recompute` (fork) | `/recompute` | 离线重算: 发起、运行列表、逐片结果与采用 |
| `release_versions` (fork) | `/release-versions` | 影片版本: 自动识别结果与手动选择 |
| `review_rejudge` (fork) | `/reviews` | 冲突审核重审: 预估、执行、日志与撤销 |
| `review_suggestions` (fork) | `/review-suggestions` | 演员待审的大模型建议与批量确认 |
| `series_shelf` (fork) | `/series-shelf` | 片库「系列」页签 |
| `site_cookies` (fork) | `/config/sites` | 站点 Cookie: 导入、列出、测试登录 |
| `site_pauses` (fork) | `/sites/pauses` | 站点暂停状态 (只读) |
| `source_gaps` (fork) | `/metadata`, `/online-backfill` | 「暂时找不到」的逐站记录与再试 |
| `sr` (fork) | `/sr` | 待超分海报的计数 |
| `startup` (fork) | `/system/startup-steps` | 告警栏的「再试一次」 |
| `surfshark` (fork) | `/network/surfshark` | Surfshark 节点列表 |
| `transcode` (fork) | `/transcode` | 视频转码: 排队、挑原档、替换与换回、上传; 见 [transcode.md](transcode.md) |
| `undo` (fork) | `/undo` | 修改记录: 查、看内容、放回 |
| `unmask_records` (fork) | `/unmask-records` | 打码还原的记录与人工审定 |
| `unresolved_reviews` (fork) | `/reviews` | 落盘前确认的汇总与封面 / 演员字段待审的处理 |

(fork) 写接口要么界面上有入口, 要么在接口说明里写「只给程序 / 脚本用」(`tests/api/test_write_api_has_entry.py` 检查).

OpenAPI 列出参数, 不表达组合语义:

- 片库的关联分类组默认 AND, 仅指定任一匹配的组改用 OR; 标量分类与媒体库的组内语义固定为 OR. 演员的用户标签组同样默认 AND, 可选 OR. 空组不限制结果, 各组与其它条件始终求交. `saved_query_id` 不支持 `data` 实体 (400). 关联文件布尔条件: True = 至少一份具备, False = 没有任何一份具备. 片库 id 组上限在去重后计算; 关联分类每组只生成一条子查询.
- GET `/media` 的相位 query 作用在单行列上; `uncensored` 与 `content_type` 是例外: 两者都按所属条目判定 (`uncensored` = 条目无码或这一份带无码标记, `content_type` = 条目类型), 未绑定条目的文件只看自身标记、不命中任何类型; 布尔侧按空值安全比较. 未知 `definition` → 422; `SD` / `HD` 是 `480p` / `720p` 的别名 (大小写不敏感, web 侧同名映射在 `web/src/lib/exhaustive-maps.ts`, 改一处须同步另一处), 归一后照常筛选; 相位列不纳入 PATCH.
- 手动裁切基准是源图**当前本地文件**像素 (原图尺寸; 超分成品另存, 不影响): 海报以 `thumb_urls[0]` 为源并替换 `poster_urls`, 演员头像以 `image_urls[0]` 为源并前插保留原图; 库路径海报不受影响. locator 见 [data-model.md](data-model.md).
- `GET /metadata` 的 `sort_by=random` 必须与 `seed` 同时出现 (缺种子 422); `seed` 是 32 位无符号整数, 越界 422. 排序键只依赖行 id 与种子, 同一 URL 翻页稳定, 换种子即换一批. 该排序忽略 `order`, 升序与降序返回相同顺序; 提供 `semantic_query` 时排序被接管, 种子不再必需. 其余排序字段忽略 `seed`. 排序键没有索引, 每页都要算出全表再排序; offset 越大跳过越多, 深页明显变慢, 档位由调用方控制.
- `GET /unmask-records` 列出打码还原的当前记录与依据 (`pending_only`、`field`、`metadata_id`、`offset`、`limit`; 每条带打码处 `spans` 或补回的类别 `tag_items`, 以及这条记录对应的当前人工判定 `decisions`); `POST /unmask-records/{id}/resolve` (`{decisions: [{start, masked, action, fill?, note?}], rescrape?}`, `action` 为 `fill` / `keep_masked` / `skip_category` / `null` 撤销) 写第二层人工判定, 有改动且 `rescrape` (默认真) 时排一次缓存重刮 (带 `no_organize`, 不带出整理), 返回 `written`、`rescrape_task_id` 与更新后的记录; 对不上记录里的打码处或类别、填的字不等长或含打码字、文本字段用「这类不补」、标签用填字或保留打码 422, 记录已被取代 409, 记录或影片不存在 404; `GET /unmask-records/tag-sources` 按来源统计只有一个收录站给的补回类别 (部数、类别数、是否已在 `unmask.tag_exclude_sources` 里). 见 [task-system.md](task-system.md) 打码还原的人工判定.
- `GET /metadata/{id}/costars` 列出名单不空时漏掉的共演的处置记录 (第二层 `costar_records`: 已补入 / 待审 / 已撤回, 带来源与站点组), `POST /metadata/{id}/costars/revoke` (`{name}`) 撤回一条 (之后重刮不再补; 已写进名单的人重刮一次才去掉); 影片不存在 / 没有这条记录 404.
- `GET /costars?status=pending|adopted|source_gone|revoked&offset&limit` 跨片共演处置记录 (带番号与标题; 待审用), `POST /costars/{id}/adopt` 采纳 (记 `adopted` + `reason=approved`, 下次重刮补进名单; 重刮找不到来源时记 `source_gone`), `POST /costars/{id}/revoke` 驳回 / 撤回, `POST /costars/{id}/unrevoke` 撤销撤回 (记录转 `withdrawn` + `reason=unrevoked`, 不删; 不是撤回状态 409); 记录不存在 404.
- `POST /metadata/{id}/discard` (202) 提交 `DISCARD`, `GET /metadata/{id}/discard/archives` 查压缩包是否仍在原位置, `POST /metadata/{id}/discard/restore` (202) 提交 `DISCARD_RESTORE`; 设置不全 (没设等待上传文件夹、找不到 rar)、已弃置 / 未弃置、同条目有在途任务、压缩包缺失而没带 `clear_only` 都是 409. 请求里不在预设里的原因由接口并入 `discard.preset_reasons`. `GET /metadata` 的 `discarded` 筛选弃置状态. `GET /config` 与其它密钥字段一样遮蔽 `discard.password` (`x-secret`), 任务记录导出里也脱敏. `POST /metadata/discard/movie-nfo/backfill` (202) 提交 `DISCARD_MOVIE_NFO`, 给已弃置的影片一次性补写 `movie.nfo` (弃置片在 Emby 里保留完整元数据的副本, 见 task-system.md 弃置); 只能由用户触发, 不进 `POST /tasks` 通用入口, 已有同类任务在排队或运行时 409; 有进度、可取消, 结果 (补写 / 已最新 / 跳过 / 库忙跳过 / 失败的数量, 逐个文件夹的原因与 Emby 自建 NFO 提示) 留在任务记录里.
- `POST /metadata/batch` 与 `POST /actors/batch` 是只带 `ids` 的动作信封: 请求体为 `{ids, action}`, 响应 `{changed, unchanged, deleted|cleared, missing, skipped}`, 字段按 `action` 解释, 未定义的结果恒为空. 影片的动作是 `favorite` / `unfavorite` / `delete`, 演员是 `favorite` / `unfavorite` / `clear_person`. 收藏由服务端按 `feature_tags.favorite` 现解析标签名并挂载 / 卸载同名用户标签, 调用方不读配置; 配置语义见 [config.md](config.md). 需要额外参数的动作不进这个信封, 仍是独立端点: `/metadata/batch/scrape` (缓存开关与内容类型; 另有 `no_organize` 要求这批重刮不排自动整理)、`/metadata/batch/user-tags` 与 `/actors/batch/user-tags` (标签 id)、`/actors/batch/gender` (目标取值).
- `PUT /metadata/{id}/locks` 与 `PUT /actors/{id}/locks` 整体替换锁定字段集合; 锁语义见 [data-model.md](data-model.md)「字段锁定」.
- 信息完整度 (`db/completeness.py`): `GET /metadata` 的 `missing` (可多值, 缺任一项即命中)、`missing_required` (缺任一必需项, 不含「来源没有」的; 必需项取自设置 `completeness.required`)、`required_source_none` (任一必需项「来源没有」)、`missing_unscraped` (`missing` 排除「来源没有」的缺项) 与其它筛选、`search`、分页同一条 SQL. 「缺」只看条目自身取值 (空串 / NULL / 空列表; 评分看个人评分、综合评分与 `scores`; 剧照看任一站点有图; 封面 / 海报 / 剧照 / 预告片属于 `scraping.download_resources` 的种类时, 还要至少一个地址在资源表有非占位行, 内部地址直接算, 剧照另认存档键, 地址列表在但都没下到算「缺」); 「来源没有」要求条目至少有一份网上站点的 `raw` 快照 (旧 NFO 快照不算) 且这些快照里该项都没有取值 (演员只算非男演员的真名), 没有网上快照的条目无从判断, 还有站没答复过这部片的 (`online_checks`, 见 [lineage.md](lineage.md)) 尚未查完, 都只算「缺」. (fork) 图片项另有一种「来源没有」: `source_gaps` 记着给出的地址都不能用 (`dead_urls`; 见 [lineage.md](lineage.md)「暂时找不到」), 界面上 `source_none` 显示为「暂时找不到」(接口值不变). 列表项与详情带 `missing` (缺的必需项) 与 `missing_source_none` (其中来源没有的子集), 单条写接口留空; 详情另有 `completeness` 逐项状态. **演员不详**: 网上一个站都没给演员名单时名单留空 (旧 NFO 不作依据), 去掉男演员后名单为空同样留空; 两种都落在「演员」检查项的「缺」里, 用 `missing=actors` 筛出; 列表项 / 详情的 `actors_unknown` 与详情 `completeness[演员].reason` 给原因 (`no_site_list` 网上没有名单 / `only_male` 只有男演员, 据 `raw` 快照判, 旧 NFO 快照不算来源), 有名单时为空. `GET /metadata/completeness` 给每项缺多少部, 口径是全库不含已弃置、不随筛选变化. SQL 与 Python 两份判定由 `tests/db/test_completeness.py` 对拍.
- 影片、演员与分类的收藏是两套机制: 前两者写 `feature_tags.favorite` 名的 `UserTag` 挂载, 分类写实体自身的 `is_favorite` 列. 列表与详情响应都带 `is_favorite`, 由响应组装时按配置名称现查挂载; 因此改名后既有标记不迁移, 也不再计入收藏态. 该字段三态: 单条写接口原样回实体、不查标签, 因此留空 (`null`) 表示本次响应不为收藏态背书; 只有列表与详情会给出 `true` / `false`. 写后前端一律失效并重取列表, 不按响应回填缓存, 因此空值不会污染界面.
- (fork) `GET /metadata` 与 `GET /actors` 的 `favorite=true` 只列收藏: 路由把当前名称的收藏挂载转成 id 子查询, 与查询预设取交集 (`api/support/feature_tags.py::favorite_id_subquery`), 不并进用户标签组 (否则「任一」匹配会把收藏当成其中一项); 标签还没建立时为空集. `GET /series-shelf` 是片库「系列」页签的行 (取法见 `db/repos/series_shelf.py` 模块注释), 每行的影片由调用方另按 `GET /metadata?series_id=` 取. 系列部数的总数 X: `GET /facets/series` (及单项) 的 `series_total`、`GET /series-shelf` 的 `total_works`; `with_cover` 的系列封面另给 `mosaic_urls` (满 4 部时), `GET /series-catalogs` 另给 `latest_covers`.
- `GET /facets/{kind}` 的 `favorite` 过滤与 `POST /facets/{kind}/batch` 的收藏写入只对可收藏分类成立 (`db/models.py::FAVORITE_FACET_KINDS`, 链接型的 `director` / `tag` 亦然): 传 `favorite` (取值无关) 或写收藏都是 400, 其余恒为 false, `delete` 不受此限; 空 `facet_ids` 与未登记的 `action` 是 422, 不存在的 id 计入 `missing`, 计数之和等于去重数; 规则删除不属于该 kind 的 id 同样计入 `missing`. 见 [data-model.md](data-model.md).
- 注册顺序有约束的五处: `/facets/{kind}/rules` 先于 `/{facet_id}` (否则 `rules` 被当成 facet_id); `/plugins/reload` 先于 `/plugins/{plugin_id}` (否则 `reload` 被当成插件 ID); `/tasks/batch` 与 `/tasks/worker*` 先于 `/{task_id}` (否则被当成非法整数 id); `/feeds/items` 先于 `/{feed_id}`; `/playback/sources` 先于 `/{source_id}`.
- 播放端点的形状 (流的一行、`available` / `key` / `detail` 的三种组合、Range、HLS 分片与字幕路径、404 / 502 语义) 见 [plugins.md](plugins.md)「播放源」.
- `/network/browser` 探测浏览器后端能否用于本实例: 本地引擎查模块是否在分发包内, `bsk` 调 CLI 的 `status` (HTTP 200 恒定, 结论就是响应体), Solver 只做一次 `sessions.list` 协议握手, 不渲染页面 — 真实抓取由 `/network/check` 覆盖.
- `/network/check` 的探测范围 = 当前热配置真正会请求的来源 (各类型路由的并集 + 演员资料来源 / 头像来源), 省略 `source_ids` 即全量. `source_id` 是 `str` 而非 `SiteName` 枚举 (第三方来源是 `namespace.local`, 且来源集合随插件增删变化), 未知值无法用 schema 拒绝, 不存在的 ID 计入条目返回 `SKIPPED`. 逐来源的失败只进条目, 端点始终 200 — 探测结果本身就是响应体; `reason` 只在失败时给出, `skip_reason` 只在未探测时给出, `detail` 是语言中立的补充说明 (界面原样渲染, 不翻译). 探测不进入任务队列, 也不写入站点 outcome (那是刮削任务的记录).
- 评论正文先去除首尾空白再校验长度, 全空白与超过 10000 字符均为 422. `updated_at` 晚于 `created_at` 表示正文被编辑过: PATCH 提交与库中一致的正文不写库, 也不刷新 `updated_at`, 前端据此判定「已编辑」; 排序由前端在详情响应上完成, 端点不提供 order 参数; 正文按 Markdown 存储与返回, 服务端不解析.
- `/metadata` 的语义参数: `semantic_query` 出现时接管排序, 整句只编码一次, 封面与剧照共用一次点积; 候选集来自同一套筛选 (含 `search` 与 `saved_query_id`), 无筛选时扫全索引. `semantic_kind=all|cover|still` 选参与排名的图片来源; `sort_by` / `order` 被忽略, `offset` / `limit` (上限 200) 直接分页, `total` 是候选条目总数 (按条目去重). `items` 用同一列表项模型, 命中图放在并列的 `semantic_hits` (`id` / `kind` / `resource_url` / `similarity`), 同一条目只保留名次最高的那张图; `similarity` 只在同一次查询内可比, 不设阈值; 同分按条目 id 升序, 翻页稳定. 模型未就绪时仅该参数出现时 503; 索引生命周期见 [semantic.md](semantic.md).
- `/files`: 路径解析为非严格 (虚拟 / 网络挂载盘无法规范化查询时按字面兜底), 相对 `path` 经 `base` 参数解析 (缺省 = 首个安全目录). 响应含规范 `path` (resolve 后的绝对路径), 前端文件浏览器以它为面包屑的唯一权威形态, 不做分段拼接.

## 依赖注入

端点经 `Depends` 读取 `app.state.runtime`; `agent_service` 未接入时 `AgentDep` 返回 503. Starlette WS 不支持 `Depends`, `ws.py` 手动读取同一 runtime; 插件路由经 `PluginManagerDep` 读取当前进程内的来源目录. 插件代码不从路由直接暴露 Repository 或 FastAPI 状态.

## 中间件顺序

`create_app` 先 `include_router` 再 `mount_spa` (SPA catch-all 会截获 `/api`), 最后注册 `LoggingMiddleware`. `add_middleware` 后注册者在栈外层 (`insert(0)`), 故 LoggingMiddleware 包住 TokenAuth / CORS / SPA fallback, 401 / 403 直返与内层中间件自身异常也进入请求日志. **新增自定义中间件时 LoggingMiddleware 必须仍为最外层.**

(fork) `OperationLogMiddleware` 与 `UserRequestMiddleware` 都在鉴权之内 (401 与网段 / cookie 来源的 403 不进 `operation_log`); 二者见 [data-model.md](data-model.md)「记录是谁改的」.

**免鉴权只有两条**, 都在 `middleware.py::_TOKEN_EXEMPT` 里显式登记: `/api/health` 与接入引导 `/api/agent-guide`. 其余 `/api/*` 一律要 token; 非 `/api` 路径 (SPA 静态资源) 不校验. `/api/resources/*` 另接受图片 token (`?token=` 或 Bearer), 该凭证只能读取资源, 见 [config.md](config.md). 接口文档挂在 `/api/docs`, schema 在 `/api/docs/openapi.json`, 同样受校验 —— 它们完整暴露接口结构, 不对匿名开放; 根级 `/docs` / `/redoc` / `/openapi.json` 已不注册. 浏览器无法加 `Authorization`, 只能靠登录下发的 cookie (`path=/api`), 先在 Web 登录再访问; 命令行与智能体用 Bearer.

`TokenAuthMiddleware` 与 `LoggingMiddleware` 都是 `BaseHTTPMiddleware`: 它交给下游的是包装过的 `receive`, 必须真正挂起等待才会收到 `http.disconnect`, 因此 `Request.is_disconnected()` (立刻取消式探测) 在本栈内恒为 `False`; 需要感知客户端离开的长响应改用 `DisconnectSignal` (见 [plugins.md](plugins.md)).

**浏览器来源**: cookie 认证的非安全方法要求 `Sec-Fetch-Site` 为 `same-origin` / `none`, `same-site` / `cross-site` 一律 403; 缺该头时退回 `Origin` — 无 `Origin` (脚本) 放行, 否则须与 `Host` 同 host:port 或命中 `AMANE_TRUSTED_ORIGINS` (未配置时信任开发默认 `http://localhost:5173` / `http://127.0.0.1:5173`, 因为 Vite 代理改写了 `Host`; (fork) 本 fork 的代理不改写, 见下段). Bearer 请求与只读方法不检查, `/ws` 握手同规则. CORS 只在 token 开启时全开 (`*`, 无凭据); token 关闭时只允许 `AMANE_CORS_ORIGINS` (默认空 = 同源可用, 预检不通过). 该检查按页面同源判定, 不防 DNS rebinding (那一层见下段主机名白名单). (fork, Q501) token 关闭时, `/api/` 下的写请求与 `/ws` 握手同样按此检查. 相关实现: `middleware.py::browser_source_allowed` / `::CORSPolicyMiddleware`.

(fork, Q501) **主机名白名单** (`api/host_check.py`, 防 DNS 重绑定): 在允许访问的网段之后判, 只管 `/api/*` (含 `/api/ws` 握手): `Host` 为 IP、localhost、本机电脑名、`access.allowed_hosts`、`AMANE_ALLOWED_HOSTS`、信任来源与 CORS 来源的主机名时放行, 否则 403 (WebSocket 关闭 1008). 页面本身不拦.

(fork) **允许访问的网段**: `api/client_access.py::ClientAccessMiddleware` 紧贴 LoggingMiddleware 之内, 对全部路径 (含 SPA、免鉴权的两条与 `/ws`) 按 `scope["client"]` 判定: 回环放行, 其余须在 `access.allowed_networks` 内, 否则 403. 它与 token 相互独立, 不替代鉴权. uvicorn 只采信回环发来的 `X-Forwarded-For`, 因此同机的代理 (含 dev server) 必须追加该头, 否则局域网请求全部被当成本机; `FORWARDED_ALLOW_IPS` 设为 `*` 会使该头可伪造. 「本机」只用于放行, 不得据此给予更高权限. dev server 监听所有地址, `web/vite-lan-access.ts` 负责另一半: `lanAccessGuard` 以同一判定 (询问 `/api/health`) 拦页面、模块与 HMR 的 WebSocket, `apiProxy` 固定转发选项 (追加真实地址、不改写 `Host`: 局域网地址打开时浏览器不发 `Sec-Fetch-Site`, 来源检查依赖 `Origin` 与 `Host` 一致).

## 标记与人工判定类写接口 (fork)

`api/human_only.py` 是 app 级依赖, 按匹配到的路由模板查表. `HUMAN_ONLY` 列出的接口 (各类待审决定及撤销、分类与演员与影片资料的手工修改和删除、设置、任务类型的挡住与放行、新建与删除媒体库、删除媒体文件、测试模式提交、换片与换回、115 整理执行与撤销、撤销换包、确认删除钥匙没导出的旧文件、清理数据占用、从 115 撤销弃置、弃置钥匙的退役与删除、备份的确认与移除封存、批量改写 NFO 与海报、补写弃置片 movie.nfo 与数据包、测试模式撤回与清残留、加入 / 取消 / 重新搜索下载 (写 JavLibrary「我想要」)、115 打包开始与转码上传、装插件与装卸依赖、重启程序、导出钥匙与确认已存好) 只接受两种请求: 界面请求; 同时带 `X-Amane-Operator` (名字) 与 `X-Amane-Approval` (URL 编码的 UTF-8 用户同意原话, 去掉控制字符后 4～500 字) 的脚本请求. 其余返回 403. 放行脚本时原话写入 `operation_log.approval`. CLI 的 `--operator` 与 `--approval` 发出这两个请求头.

- 取决于请求内容的接口由路由调用 `require_approval`:
  - 会改写片库或 115 文件的任务类型 (`GUARDED_TASK_TYPES`: 整理、删除、清理旧版产物、弃置与撤销弃置、弃置片 movie.nfo 与数据包、测试撤回、NFO 同步、文件标记、换片、115 整理、题材归一、分类改名同步、分类查重、演员合并、海报与图片超分、演员推送 Emby、缓存清理): `POST /tasks` 与 `/tasks/batch/submit` 提交; `/tasks/batch` 重试; `/tasks/{id}/redo-failed` 重做; 这几类的定时任务新建、修改、立即触发 (`/schedules`) 同样要求.
  - 内置助理对同一份类型名单: 提交与重试整理一律拒绝, 其余重试逐次要用户批准; 新建媒体库、改媒体库的路径与整理设置同样逐次批准. 外部通道的 `confirm` 名单也取自 `GUARDED_TASK_TYPES`.
  - `/tasks/resume` 在有未完成整理任务时选择重新提交; `/provenance/redo` 的 `nfo_write` 步骤; `/reviews/unresolved/requeue-organize` 的真排 (预演不限).
  - `PATCH /libraries/{id}` 改扫描路径、自动整理、整理与纠错去向、移动方式或任一命名模板 (`touches_library_guard`).
  - `POST /tools/{name}` 的 `submit_task`、`retry_task`、`update_library` 按工具 schema 校验后的入参, 口径同上.
- 库开启自动整理后由刮削、片长放行自动引出的整理不在此列.
- 设置 `facet_dedup.sync_nfo` 开着时, 会同步 NFO 的发起另按内容判定 (`syncs_nfo`): 提交 / 重试 / 重做带 `sync_nfo` 的演员刮削、演员合并、分类查重与重审, NFO 标签清理与标签译名修复, 残留标签翻译 (非预演); 刷新维基名字标签、演员重算、单个演员重刮. 任务内部排出的同步任务沿用发起时的审批. `/cloud115/jobs/retry` 所选作业里有撤销弃置的同样要求.
- 工具派发的其他调用按 `HUMAN_ONLY_TOOLS` 判定.
- 应用内智能体的工具调用不经 HTTP, 不受限制.
- `AMANE_E2E=1` 时自动化浏览器按界面放行, 只供 `web/e2e` 启动后端时设置; 缺省关闭.
- 新增写接口必须归入 `HUMAN_ONLY` 或 `SCRIPT_ALLOWED`, 新增工具归入 `HUMAN_ONLY_TOOLS` 或 `SCRIPT_TOOLS`; `tests/api/test_human_only.py` 检查.
- 「界面」指带有效界面专属凭据的请求 (见下节), 请求头 `Origin` / `Sec-Fetch-Site` 不说明是谁. 它用于防止脚本和智能体未经用户同意作出判定, 不是访问控制: 鉴权仍由 token 与网段限制负责.
- `UI_ONLY` 只认界面, 原话与无人模式都不行: 批准与撤销浏览器配对、打开无人模式、应用内智能体的对话回合; 放行整理类任务类型同样如此 (按请求内容在路由里调 `require_ui`).

## 界面专属凭据

- 配对过的浏览器持有会话 cookie (HttpOnly) 与请求头令牌 `X-Amane-UI-Token` (由会话密钥算出, 只在页面内存), 两样都对且同源才算界面 (`api/ui_session.py`). 库里只存密钥哈希; 撤销即时生效; 会话有效期与个数上限见设置 `access.*`.
- 签发两条路: `POST /ui-session/launch` 让后端打开本机默认浏览器, 一次性码只在网址 `#` 之后, 响应不含 (限回环来源、`X-Amane-Launch: 1`; `AMANE_UI_LAUNCH=off` 关闭); 或新设备申请 6 位码, 由已配对的界面输入批准 (有个数、次数与时限限制).
- 写请求 403 且带 `X-Amane-UI-Session` 头时, 页面续取令牌重试一次, 仍不行则提示配对.
- token 关闭 (`AMANE_TOKEN=off`) 时浏览器来源检查照常.
- 配对链接被第二次使用: 作废那个会话和它 (递归) 批准出来的会话与申请, 关掉它们开的无人模式, 它们放行的整理重新挡上 (在跑的整理不停). 改过的设置、人工判定、删除不自动收回, 它们排进队列还没开跑的整理任务 (整理本来就放行着时) 照常会跑, 它们恢复过的暂停 (worker resume) 也不退回, 按 `operation_log.ui_session_id` 查. 一次性码过期或程序重启后的第二次使用认不出.
- 换回旧库 (`api/access_generation.py`): 撤销会话、开关无人模式时换代次, 库与数据目录的 `access-state.json` 各记一份; 启动时对不上就关掉无人模式、作废全部会话并进告警栏. 整个数据目录一起退回查不出.

## 无人模式

- 只能在界面打开, 打开时选时长 (默认见设置 `access.unattended_default_hours`, 可选一直开), 到点自动关; 脚本能查 (`GET /unattended`) 能关, 不能开. 状态在表 `unattended_grant`.
- 开着时, 回环来源、报了 `X-Amane-Operator` 的脚本调审批名单里的接口不用带 `X-Amane-Approval`. 不放行: 整理类任务 (入队处另有兜底 `UnattendedRefused`)、`ATTENDED_ONLY` 的永久删除、`UI_ONLY`.
- 放行的每个请求在修改记录写「无人模式放行」与授权编号, `operation_log.consent` 记放行方式.

## 约定

**错误**: `HTTPException(detail=中文)`. 路径校验位于 `support/path_validation.py` (存在 / 类型 / `safe_dirs` → 400 / 403 / 404; `ALLOW_ALL` 时跳过边界层). `/files` 的失败映射: 不存在 → 404, 不在 `safe_dirs` → 403, 空名单 → 500, `os.scandir` 的 `OSError` (含网络盘挂载失效) → 500 + strerror detail, `PermissionError` → 403. 错误日志统一由 LoggingMiddleware 打点 (见 [observability.md](observability.md)), handler 内不自行打印.

**列表**: `media` / `metadata` / `tasks` / `facets` / `actors` 同构 `offset` + `limit` + `sort_by` + `order`, 响应 `{items, total}`; `sort_by` 是各资源 `*SortField` 枚举, 显式映射到列或计算表达式 (片库评分按个人评分、其次综合评分, 与响应 `score` 同源), 禁止反射列名. 清理清单的 `cleanup/inventory/nodes` 同样分页, 顺序由树决定, 因此没有排序参数 (见 [task-system.md](task-system.md)). `libraries` / `schedules` / `feeds` 全量无分页. `GET /metadata` 列表项不含 `raw` / `field_sources` (详情才有); `GET /actors` 的 `include_filmless` 默认 `true` (列出全部演员, 与上游一致); 传 `false` 只返回至少关联一部影片的演员 (零作品演员不删除, 只是不列出), 演员列表页前端默认传 `false` (用户可勾选「包含无作品演员」), 按已存查询 (`saved_query_id`) 浏览时前端不传; 总数、分页与其余筛选同口径, 按 id 找演员 / 选择器类入口走详情或 facets 接口, 不依赖该列表; `GET /actors` 列表项不填简介 / 别名 / 用户标签 / 源字典 / `raw` (详情仍全量); `GET /tasks` 与其 `/children` 同样不带 `payload` 与 `result`, 展开单个任务时才取详情.

**状态码**: 创建 201、任务入队 202、无返回体 204; 空 PATCH / 非法 cron → 422; 任务状态不允许的 record → 409.

**资源缓存**: `/resources/{hash}` 与 `/proxy` 因超分后同一 URL 对外内容会换成成品, 不可 immutable — `Cache-Control: public, no-cache` + `content_hash` ETag. proxy 上游失败 502, 进程内负缓存 15 分钟 (不纳入配置), 同 URL singleflight; 刮削下载不经由该缓存. 图片 token 的 proxy 请求只从缓存读取: 未命中返回 404, 不经过负缓存与 singleflight, 也不发起请求.

**资源出站**: 第三方 URL 进入下载通道前经过 `net/egress` — 协议白名单对每次请求生效, 地址判定由调用点选择 (`/proxy` 只在缓存未命中时判定; 刮削下载允许内网以支持 LAN 镜像), 重定向逐跳复查. 地址判定只拒绝指向本机与内网的段, fake-IP 与 DNS 封堵应答照常放行, 连接失败按上游失败处理; 主机名解析到内网的拒绝不是确定性失败 (本机 DNS 应答会被改写成 127.x), IP 字面量的才是, 下图调用方据此决定是否退避. 判定依据本机解析 (先经 TCP 向系统 DNS 查询, 查不到再走系统解析器: `net/tcp_dns.py`), 不防御 DNS rebinding, 也约束不了由代理解析目标的路径 (HTTP 代理、`socks5h`、TUN): 经这类代理发往已登记站点域名 (来源入口主机与图床域) 的请求只校验协议, `/proxy` 的预判与实际发出同走 `WebClient.ensure_egress` (`net/proxied_egress.py`); `/proxy` 另按内容兜底: 不论是否命中缓存, 只回放按内容判定为图片的文件, 下载到非图片时不写入资源记录. 浏览器渲染通道不经该客户端, 不受这条判定约束.

**资源响应类型**: 按文件头判定, 扩展名白名单兜底, 都不命中时附件下载 + `nosniff`. 记录里的媒体类型不参与该判定.

- **批量提交任务的请求体拒绝未知字段 (Q190, 同 Q170)**: `/metadata/batch/scrape`、`/metadata/discard/batch`、`/metadata/discard/restore/batch` 带不认识的参数 (例如 `dry_run`) 返回 422, 不提交任务.
- **批量**: 命名分两层 — `batch` 后接**主体** (不接即资源本身), 动作进 body 的 `action` 当且仅当同一主体下的动作共享同一份参数 (`/metadata/batch` 的 favorite / unfavorite / delete, `/actors/batch` 的 favorite / unfavorite / clear_person, `/tasks/batch` 的 cancel / delete / retry, `/facets/{kind}/batch` 的收藏与删除, `/feeds/{id}/items/batch`, 两条 `batch/user-tags` 的 attach / detach); 参数形状不同或只有单动作时动作进路径 (`/metadata/batch/scrape`, `/media/batch/delete`, `/actors/batch/gender`, `/facets/{kind}/rules/batch/delete`, `/tasks/batch/submit`). 判据是参数形状而非动作用途: 只共享 `ids` 就足以合并, 需要各自独立参数 (scrape 的 use_cache、gender 的取值) 才拆到路径. 不存在的 id 一律计入 `missing` 而不报 404, 参数级错误 (403 路径越界 / 422 参数互斥) 仍是整请求错误, 其余条目照常处理 (不是 all-or-nothing 事务). `skipped` 的语义与是否存在都按端点自定, 不要跨端点套用, 各以响应模型与对应模块文档为准: 有的数请求内重复条目 (`/metadata/batch`、`/actors/batch`), 有的数无番号条目 (`/feeds/{id}/items/batch`, 见 [feeds.md](feeds.md)), 有的数不可执行的任务 (`/tasks/batch`), 有的根本不回该字段 (`/actors/batch/gender`、`/facets/{kind}/batch`). 只有 `missing` 是可通用的: 不存在的 id 计入它而不报 404. 单条写入复用所属批量端点 (单元素列表).
- **批量落库**: 一个批量请求不在服务端逐条提交 — 实体批量写各自一次事务与一次 `IN` 查询 (演员删除的别名判定逐实体进行); 任务批量入队 (`/tasks/batch/submit`) 逐项与 `POST /tasks` 同形且不设类型白名单, 按 `task_type` 合并为每类一次入队事务, 其 `missing` 只覆盖目标实体不存在的 404, 同番号不同文件各建一条 (逐文件结算不合并). 同一文件已有排队中 (QUEUED) 的刮削任务时不新建: 新载荷覆盖旧任务, 批量端点把它的 id 放进 `task_ids` 并计入 `overwritten`, 单条端点返回该任务. 逐条循环提交不允许, 前端多选一律走批量端点 (见 [frontend.md](frontend.md)). `/tasks/batch` 的选择集是 `task_ids` **或**与列表同形的 `status` / `type` (两者互斥; (fork) `task_ids` / `status` / `type` / `group_id` 至少给一个, 什么都不给或键名拼错回 422, 不当「全部任务」; 后者可加 `group_id` 限定到一个请求, cancel 按 `task_ids` 时可加 `include_descendants`, 见 [task-system.md](task-system.md)「取消」): `cancel` 把排队 / 运行中标 `failed` 而不删行 ((fork) 可选 `by` = `user` / `system` (不传时界面请求算 `user`, 其余算 `system`) 与 `reason` (短文本, 仅 `by=system` 用): `user` 记错误文案「已由用户取消」, `system` 记「已由系统取消（reason）」, 没给 reason 就是「已由系统取消」; 两种都算已取消、不算失败 (统一用 `is_cancel_error`, SQL 用前缀匹配); **Claude 线程或脚本取消任务必须传 `by=system` 和 `reason`**, 否则界面上会显示成用户自己取消的; 程序内部取消 (如恢复时重新提交) 也记系统取消), `delete` 只动终态并清除磁盘产物, `retry` 只对 `failed` 按原 type / payload / priority 再入队并返回新 `task_ids`, 求交后为空则 `affected=0`. `delete` 的 `skipped` 拆成两个原因计数: `skipped_status` (状态不适用, 如排队中) 与 `skipped_pending_descendants` (任务还有排队 / 运行中的后续任务, 为保住链根而跳过) 与 `skipped_failed_descendants` (后续没有排队但有失败、本次没一起清除; 排队优先归前者), 其余 action 只有 `skipped_status`; 任务列表项的 `pending_descendants` 与 `failed_descendants` 让界面预先标出这类任务. FeedItem 的历史操作是单端点 + 单一 action, 语义见 [feeds.md](feeds.md). 用户标签挂载 (影片 / 演员各一端点) 与标签新建 (`POST /facets/user_tag`: 按名称取回或新建, 响应与入参同序) 都只有批量入口: 未知标签 id 是请求级 404, 不存在的实体计入 `missing`, 已处于目标态计入 `unchanged`.

## WebSocket

`/ws` 只接收不发送, 协议层 PING/PONG. 事件含逐任务的 `task.*` 与合并节流后的 `task_group.updated` (每约 1.5 秒一条, 带变化的 `group_ids`, (fork) 另带 `pending_task_types`). 前端入站处理集中在 `web/src/lib/connection.ts`, 各 store 的消费见 `web/src/stores/`; EventBus 须最先初始化见 [architecture.md](architecture.md).

(fork) 批量收藏、批量用户标签、批量改性别: 有改动时应答头 `X-Undo-Batch` 给修改记录批次号, `POST /undo/batch/{batch}/restore` 只撤这一步改过的 (`db/repos/undoable.py`).
