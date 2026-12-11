# 任务系统

> Payload 结构与 handler 步骤见源码 (`src/amane/handlers/`, `src/amane/scheduler/worker.py`). 本文记录任务职责边界、入队互斥、后继契约与仍生效的禁止事项.
> 数据所有权见 [data-model.md](data-model.md), 启动顺序见 [architecture.md](architecture.md), 日志隔离见 [observability.md](observability.md).

## 任务职责边界

元数据是中心, 文件系统是派生. 影片侧主任务互不内嵌:

| 任务 | 职责 | 排除范围 |
| ------ | ------ | ------ |
| `REFRESH` | 扫描增删、注册 MediaFile、fan-out SCRAPE (`use_cache` 原样转发); 整库范围时顺带写入清理清单 | 移动文件、写 NFO |
| `SCRAPE` | 联网聚合 → DB → Resource; `media_file_id` 只作查询输入 (番号 / oshash) 与回写关联 | 库内移动 / NFO |
| `ORGANIZE` | 范围内已有 Metadata 的 MediaFile 按路径模板落盘, 并删除本次腾空的目录; 缺资源时 `acquire` 可出站 HTTP | 扫描磁盘、运行爬虫、修改 Metadata |
| `SCAN_INVALID` | 遍历库产出清理清单 (文件黑名单 / 小于最小视频大小 / 残留目录 / 空目录), 写入进程内清单存放 | 一切写操作 |
| `DELETE` | 按清单标识删除文件与目录, 删对应索引, 按需剪枝 | 整库重新扫描、重新生成清单、写 NFO、回收 Resource |
| `DISCARD` | 弃置影片: 把条目全部视频与外挂字幕打成 rar 放进等待上传文件夹, 校验后移出媒体库, 写弃置状态 | 联网、修改元数据字段、清理番号文件夹里的图片与 NFO |
| `DISCARD_RESTORE` | 撤销弃置: 校验 rar 后解压放回原位置并重新登记, 清弃置状态; 或只清状态 | 删除 rar、联网 |
| `SEMANTIC_INDEX` | 遍历 Metadata 编码封面与剧照, 对账写 `{data_dir}/embeddings.db`; 首次运行会下载模型 | 不动文件、不写 Metadata |
| `SEMANTIC_BENCHMARK` | 抽样本地封面与剧照测嵌入吞吐与文本查询延迟, 不写索引 | 不动文件、不写 Metadata / 向量 |
| `SERIES_REFRESH` | 为本地系列确定 DMM 系列 ID (快照 `series_id`、r18 镜像、DMM 详情页), 拉取该系列全部作品并并入清单 (只增不删, 来源不再给出的标 `in_source=false`, 首次不标「新」); 不给范围时刷新全部系列; 连续 5 次请求失败即中止. 可作定时例行, 不自动建 Schedule | 刮削缺片、写 Metadata / Resource |
| `FACET_DEDUP` | 片商 / 发行商 / 系列 / 演员 / 标签的重名查重 (演员另到 sougouwiki 核对艺名): 比对键相同的自动合并; 片商 / 发行商 / 系列 / 标签另按规则候选与大模型分组, 把握不低于 `facet_dedup.min_confidence` 且开着 `auto_merge` 的自动合并, 其余写成待审行 | 联网 (仅大模型)、修改影片其它字段、写文件 |
| `TAG_TRANSLATION_REPAIR` | 补救标签译名 (标签翻译开着且目标是中文才运行, 可重复执行, 中途失败重跑接着完成): 先删「源是目标字形 (不含假名)、目标不是目标字形或含假名」的标签别名规则 (不要求与译名行同键, 逐条记进任务结果并打警告日志); 再按片改回被误译的标签 (被删行的译名在库里还有标签时, 只有该片站点原始标签里含原文、不含译名的才改回原文的目标字形; 没有站点原始标签的片不动并计数; 译名仍是别的原文的译名、本身是另一被删行的原文、或原文对应多个时不改); 库里标签纯汉字转目标字形 (同键里已有目标字形的实体就并入它)、含假名按译名表 (查不到不动, 表里的译名也转目标字形), 改名前新名会被别名规则改走的跳过, 单次改名出错回滚并计数, 不动 VR 标签 (判定先做 NFKC); 同键标签并成一个; 再按片去掉「含假名的原词与译名表里它的译词并存」中的原词 (台账 Q27, 全局改名没成时的收尾); 全程只改库与 NFO、不新增别名规则; 最后才删译名表里 `manual` 为假、原文无假名 (含半角片假名)、无拉丁字母的中文目标语言行. 改名按「改名集合 → 实际受影响影片」分组, 每个阶段结束 (含中途失败) 就提交 `NFO_FIELD_SYNC`, NFO 改名不动 VR 写法. 经 `POST /tasks` 提交, 入口在标签译名表面板 | 联网、调用大模型、修改影片其它字段 |
| `NFO_TAG_REPAIR` | 补救旧 NFO 导入的标签 (不依赖标签翻译, 可重复执行, 分批提交, 中途失败重跑接着完成): 去掉库里与 `parsing/generated_tags.py::is_generated_tag` 同口径的生成型标签 (文件属性标记与「名: 值」伪标签、按片比对番号的番号前缀、促销活动名), 把 `X·4P` 拆成 X 与 `3P・4P` (X 须是库里已有的标签或本身是生成型, 落到同比对键里影片数最多的实体; 拆出的部分再按生成型判一次, 并过标签治理规则: 屏蔽的不写并计数、别名的写目标名; 没有依据的计数不拆), 删掉这次换掉的、没有影片关联且非收藏的标签实体 (不动本来就孤立的); 同口径清洗 `nfo_field_reviews` 里标签记录存的 `nfo_value` / `online_value` (改判与重试写库前也再洗一遍, 自定义值不动); 顺带删译名表里原文是生成型标签 (`is_generated_tag` 判真, 如「帧率:60FPS」) 的 `manual` 为假的行; 每批先对促销、番号前缀与拆分提交 `NFO_FIELD_SYNC` (受 `facet_dedup.sync_nfo` 控制) 再改库, 建任务失败时库没改, 重跑不丢同步, 文件属性标记仍由 `nfo_marks` 的文件标记补丁管, 不因库里去掉而删 NFO 里的. 经 `POST /tasks` 提交, 入口在标签译名表面板 | 联网、调用大模型、修改影片其它字段 |
| `GENRE_CANONICALIZE` | 按 JavLibrary 类别表收敛库里的标签 (管线与优先级见 [llm.md](llm.md) 「标签类别表」): 灌入内置种子 (库里来源为种子的行按当前内置值更新) → 未知标签交大模型两轮判定 (第一轮把握 ≥ 0.8 生效, 否则带证据再判, ≥ 0.7 生效, 余下进待审; 大模型说「属性丢弃」的一律只进待审, 不自动删) → 按批重算影片标签并 `set_film_tags` 写库 (同批换掉的标签实体随之删); 拼坏的 `X·4P` 拆开计入 `split` (不算丢弃). 设置、翻译器与判定器每次任务开始时经 `HotSource` / `judge_factory` 重取 (判定器用完关闭连接). **只改库, 不建 `NFO_FIELD_SYNC`、不写任何 NFO** (未整理片在存储上的旧 NFO 不许改写, 新 NFO 由整理按库内数据写出). `dry_run` 只算数不写库、不联网 (不翻译、不记待审行, 所以待审数与翻译相关的数字和正式执行不同); `tags` 只处理挂有这些标签的影片, 同时按待审行记下的原文 (`raw_names`) 找 (待审改判后按标签生效); 可重复执行. 结果带判定命中来源计数 (`hit_table` / `hit_seed` / `hit_manual` / `hit_llm` / `hit_learned` / `new_llm` / `pending` / `miss_rate`, Q104). 会把库里 `raw.javlibrary.genre_codes` 里类别表没有的 JavLibrary 隐藏类别登记进 `learned_genres` 并直接当类别 (Q102, 见 llm.md). 经 `POST /tasks` 提交, 入口在标签页「类别表」面板 | 写 NFO、重刮、调大模型以外的联网 |
| `TAG_TRANSLATE_LEFTOVER` | 翻译库里含假名、译名表无条目的标签 (不重刮; 需标签翻译开启且翻译器可用, 否则失败不静默跳过); **先问类别表** (`GenreCanonService.decision`): 已映射 / 表外分类 / 属性类的直接换成规范名或丢弃 (不翻译、不写译名表、不建 NFO 同步, 译名译成了已映射的名字时同样), 待审的跳过; **补救任务的远期顺序**: `NFO_TAG_REPAIR` → `GENRE_CANONICALIZE` → `TAG_TRANSLATE_LEFTOVER` (`TAG_TRANSLATION_REPAIR` 若要跑放在 `NFO_TAG_REPAIR` 之后): 候选取有影片、`tag_needs_translation`、`match_key` 不在译名表的标签 (manual 行因此不会被覆盖); 促销 / 拼接 / 属性类 (`noise_reason`: 本任务的粗判并上 `parsing/generated_tags.py` 的 `is_promo_tag` / `is_generated_tag` / `split_glued_tag`, 后者按当前与默认 `nfo.tags` 写法, 所以旧 NFO 导入的生成型标签不会被送去翻译) 记跳过不送翻译. 经 `TagTranslator.resolve(persist=False)` 翻译 (查表、提示词与译名清洗同刮削), 译名仍含假名或翻译失败的不改、记进结果 `items`. 新名取目标字形, 同键已有无假名标签就并入它的写法 (`canonical_tag_name`), 被屏蔽 / 别名规则改走的跳过. 有要改的先 `backup_sqlite_database` (`backups/` 里保留份数与孤儿清理共用, 失败即整体不改), 再逐个 `move_library_tag(keep_rules=False)`, 改成功立即登记 NFO 同步, 然后 `add_tag_translation` 写非手动译名 (出错只记「译名表未写入」, 与并发写入的不同译名以表为准再改一次), `follow_tag_translations(skip_manual=True)`; 最后经 `submit_rename_sync` 按 `facet_dedup.sync_nfo` 提交 `NFO_FIELD_SYNC` (关着时结果 `nfo_sync_disabled`). 任务在队列里执行, 备份与改名之间运行时的其它写入不在快照里, 需要时从备份整体还原. `dry_run` 只翻译出清单, 不写表、不改库、不备份. 经 `POST /tasks` 提交, 入口在标签译名表面板 | 联网、调用大模型、修改影片其它字段 |
| `NFO_FIELD_SYNC` | 合并或改名后, 受影响影片的 NFO 里片商 / 发行商 / 系列 / 演员 / 标签的旧名按比对键换成新名 (标签按 `nfo.tags.genres` 的写法模板匹配 `<genre>` / `<tag>`; `FacetRename.extra` 让标签旧名换成新名后紧随写入其余名字, 新名为空表示删除命中的元素); `reorganize` 时对相关库提交整理 | 联网、修改数据库、动图片 |
| `VIDEO_INFO_BACKFILL` | 给没有实际片长 (`media_files.duration` 为空) 的文件补读视频信息: 只读容器头, 同时读取的文件数由 `video_info.probe_concurrency` 限制 (默认 2); 已有片长的跳过, 每读完一个就写库, 中断 / 取消后再提交即从没读过的接着做; 结束后对范围内全部已绑定影片做片长核对 | 只读文件头、修改 `media_files`、写 / 撤「片长不符」审核 |
| `ACTOR_PUSH` | 读取演员与已落盘头像, 匹配媒体服务器的同名人物并写回字段 / 主图 | 创建人物、修改影片、补下载头像 |
| `ACTOR_OVERVIEW_TRANSLATE` | 只翻译演员简介、不重抓: 演员刮削成功后按需入队的后继 (简介非空、翻译启用; 此时推送不再由刮削入队, 而由本任务处理完后入队, 先翻后推), 也可经 `POST /tasks` 提交补译 (`actor_ids` 空 = 全部有简介的演员, 至多 1000 个; `force` 假只处理没翻过或上次失败的, 真则忽略记录与缓存重做, 且 `actor_ids` 为空时须 `confirm_all=true`; `force_lang` 手动按日文 / 英文翻译, 必须指定演员). 优先级 -2, `worker.type_concurrency` 默认限为 1. 走影片简介同一个翻译器实例 (并发上限 `llm.max_concurrency`、限速、请求超时与失败重试一次都是它的), 任务内按演员串行. 只写第二层译文, 不改 `Actor.overview` (分层见 [data-model.md](data-model.md)); 失败保留原文并记 `failed`, 手写 (`manual`) 的简介记 `skipped`, 锁定的站点简介照常翻译, 翻译期间原文被换掉的结果作废. 显示值变了的演员入队 `ACTOR_PUSH` (需媒体服务器与 `actor_scraping.auto_push`). `POST /actors/{id}/translate-overview` 幂等 (只复用同演员、同样是重新翻译且还在排队的任务), 简介为空 / 手写 / 翻译未启用返回 409; `GET /actors/overview-translate-count` 给全部重译的确认框. 翻译器不可用时刮削后继 (`push_after`) 仍入队推送, 用户取消的任务不补排 | 联网 (本机大模型)、写演员翻译记录 |

标签规范化类任务 (`NFO_TAG_REPAIR` / `GENRE_CANONICALIZE` / `TAG_TRANSLATE_LEFTOVER`) 不受 tags 锁限制、也不改锁 (锁只挡刮削覆盖).

`CLEANUP` / `UPSCALE` 扫描 DB / Resource; `ACTOR_SCRAPE` 刮人物; `ACTOR_PUSH` 写媒体服务器; `R18_IMPORT` 导入 dump. 上述类型均不执行影片落盘.

ORGANIZE 的入队来源只有三处: API / Agent 提交, retry 重跑, 库开启自动整理后的链式后继; DELETE 同样只经 API / Agent 提交. Handler 内不许直接 `create_task`, 后继一律经 `TaskResult.followups` 进入完成事务. Watcher 只注册文件并按 `automation` 入队 SCRAPE, 完整的扫描与落盘仍须提交 REFRESH. 手动把 `priority=-1` 用在整理上**不**使它等待刮削完成: 当时尚未刮削完成的文件会被跳过, 须再次运行 ORGANIZE.

ORGANIZE 只读取范围内的 `MediaFile` 行: 缺省为该库全部索引, 显式 `path` 按前缀过滤, `media_file_ids` 为勾选快照 (含其它库的 id 则 422); 后两者同时给出则 422. 库根必须是已存在的目录, 否则失败; `media_file_ids` 未给出且 path 为子目录时该子目录也必须存在 — 避免网络盘掉线时把选中行当失效索引删掉. 无 Metadata 的行与命中文件黑名单 / 最小视频大小 / 预告片规则的行跳过落盘; 路径落在保留目录内的行删除索引. SCAN_INVALID 的 `path` 同样可限定子目录. 整理默认与预告片跳过正则见 [data-model.md](data-model.md).

入队互斥在 `create_task`: queued / running 的 ACTOR_SCRAPE 按 `payload.actor_id` 复用已有行; ORGANIZE 与 DELETE 每次提交都新建行, 禁止复用, 同库的二者共用 `LibraryTaskLocks` 在执行期串行 (都在同一棵树上动文件); DISCARD / DISCARD_RESTORE 也共用它 (按库 id 升序取锁), 且按 `payload.metadata_id` 在入队前互斥 (见下「弃置」). 不同库 / 不同演员仍并行. `ACTOR_PUSH` 不做入队互斥: 重复推送按当前服务器状态重算, 是幂等的. API、Agent、链式入队、retry 都经由 `create_task`, Worker 不按类型加锁; 终态之后允许再入队; 互斥不比较 payload 其它字段. 检查与插入使用同一[写事务](database.md#写入事务边界).

## 任务图 (TaskLink)

后继任务只经 `TaskResult.followups` 进入完成事务:

- **动态后继**: handler 在执行期间才确定后继数量与 payload, 经 `TaskResult.followups` 返回. REFRESH→SCRAPE、RESCRAPE→SCRAPE / ACTOR_SCRAPE、SCRAPE→ACTOR_SCRAPE、ACTOR_SCRAPE→ACTOR_PUSH 都是这一形态. ACTOR_PUSH 只在 media server 已配置且 actor_scraping.auto_push 开启时产生, 优先级为 -1; 推送失败不回传父任务.
- **统一完成事务**: worker 成功路径调用 `Repository.complete_task_with_followups` — 一个事务内完成父任务、创建子任务 (复用 `create_task` 的入队互斥)、写 `TaskLink` 边; 父完成与子创建原子, 失败路径不产生后继. 两个父任务并发派生同一互斥键时复用同一行. 状态迁移一律为带源状态谓词的单条 UPDATE: 认领只认 QUEUED, 完成与运行中失败只认 RUNNING, 失败接受 QUEUED / RUNNING; 命中 0 行即状态已被并发改动, 不覆盖终态也不派生后继.
- **`TaskLink`** 是父子边真值: `(parent_task_id, key)` 唯一, `key` 须在父节点内区分后继 (fan-out 带实体 id); 完成事务对同 key 只留第一条. 删除任务时清理其边, 不删除另一端任务.
- **链聚合**: `tasks.root_task_id` 记录链根 (根指向自己), 一棵链一次 `list_tasks_by_root` 取回. 任务列表默认只显示链根, `child_count` / `child_status` 是直接后继的数量与状态分布, 折叠节点据此显示. `pending_descendants` 是仍排队 / 运行中的后裔数 (含多层, 菱形多父只算一次), 只对已完成 / 失败的任务按页批量计算 (`pending_descendant_counts`, 按层取边, 无逐任务查询), 其余为 0; 大于 0 的任务会被「清除」跳过 (后继还在排队, 删掉链根会让它们在列表里消失), 界面显示为「已完成, 后续排队 N」. `failed_descendants` 是失败的后裔数 (同批计算, 同一次遍历); 后续没有排队但有失败的任务, 单独「清除已完成」同样会被跳过 (失败子任务不在本次删除集合内), 界面显示「已完成, 后续失败 N」 (排队优先).
- **筛选与 roots_only 正交**: `GET /tasks` 带 status / type 筛选时在 SQL 中匹配**全部**任务 (含子任务), 再 `DISTINCT COALESCE(root_task_id, id)` 还原链根行, 因此「父已 DONE、子排队中」时仍能看到父根行. 裸任务 (root 为空) 按自身 id 精确匹配.
- **删除保护**: 待删集合里存在**不在该集合内的后裔**的节点跳过; 「清除已完成」遇到父 DONE、子有成有败时保留父节点作为链根.
- **重试为独立再次运行**: `retry_tasks` 克隆为**无根裸任务**, 不继承原任务链归属, 完成后自成新链.
- **树视图 API**: `GET /tasks/{id}/children` 返回直接子任务 (含出边 `link_key`); `GET /tasks?root_task_id=` 取整链. 批量操作须同时失效列表与 children (见 [frontend.md](frontend.md)).
- 静态 continuation / on_failure / 多父 join 尚未实现, 见 `docs/roadmap.md`.

## 请求分组 (task_groups)

任务页的列表单位是**一次请求**, 不是单个任务. `task_groups` 一行一次请求, `tasks.group_id` (可空, 索引, 无外键: 与 `root_task_id` 同理免去 SQLite 重建大表) 记归属. **归属只认 `group_id`, 绝不按任务号推断** (任务号会被复用).

- **建组入口** (`TaskGroupKind`): 扫描 (`POST /tasks` 的 `refresh`、新建库时的首次扫描, `scan`, 标题为库名); 其余 `POST /tasks` 提交 (重刮、库级整理、系列刷新、演员推送、R18 导入、清理、删除、无效文件扫描等, **除单部刮削与单个演员刮削外**) 各建一组 `submit` (`params.task_type`, 有 `library_id` 时标题为库名); 批量提交 (`/tasks/batch/submit`、`/metadata/batch/scrape`、订阅源条目批量刮削, `batch_submit`, `params.source` 区分); 重新开始 (`restart_unfinished`, 含启动时与 `/tasks/resume`, `resume`); 重试失败 (`/tasks/batch` 的 `retry`, `retry`); 重新裁决 (`/nfo-reviews/readjudicate`, `readjudicate`); 重新翻译 (`/tasks/retranslate`, `retranslate`); 定时任务 (`CronScheduler` 每次运行一组, 标题为计划名, `schedule`; 订阅源每次检查有条目入队时也建一个 `schedule` 组, 标题为源名). 审核页「重试」(`ReviewRetryService`) 每次提交建一个 `readjudicate` 组 (`params.source = review_retry`), 重试派生的重刮与整理归它 (没有后继时不建). 预览 (`dry_run`) 与没有可入队项时不建空组.
- **零散任务**: 其余入口 (手动单部刮削、单个演员刮削、测试模式撤回等) 没有显式组, 归一个**常驻**的 `loose` 组 (显式或上下文给的组已被清除时同样落回 `loose`) (迁移预置, 缺失时入队当场补建; 按「常驻一行」而非按天, 最简单). 它的清除只删任务, 组行保留.
- **继承**: 完成事务里的后继 (`complete_task_with_followups`) 取父任务的 `group_id` (父无归属的存量行落 `loose`); worker 执行任务时把其组写进 `ContextVar` (`db/task_group_context.py`), handler 内直接 `create_task` / `submit_scrape_tasks` 的任务因此沿用同组. 缺省顺序: 显式 `group_id` > 上下文 > `loose`.
- **共享与合并**: 互斥键去重的任务 (`ACTOR_SCRAPE` 按 `actor_id`, `DISCARD` 等) 被后来的请求复用时**保留首个组** (只在原归属为空时补上), 计数按 `group_id` 记, 因此后来的请求组里看不到它. 刮削覆盖排队中的任务 (`submit_scrape_tasks`) 时, **仅当显式给了组** (批量重刮 / 重新翻译 / 重新裁决) 才把该任务改归新组, 单部手动提交的覆盖不动归属.
- **迁移回填**: `06c77c47af29` 把存量任务全部归入一个 `history` 组 (旧任务没有请求归属信息, 单一历史组最简单可靠), 按 id 区间每 5000 行一条 `UPDATE`; 空库不建历史组; 同时预置 `loose` 组. 三万行表回填为秒级 (见 `tests/db/test_task_groups_migration.py`).
- **计数口径**: 阶段 = 刮削 (`SCRAPE` / `RESCRAPE`)、整理 (`ORGANIZE`)、演员 (`ACTOR_SCRAPE` / `ACTOR_PUSH`)、其他. 用户取消的任务 (`FAILED` + `TASK_CANCEL_ERROR`) 单独计 `cancelled`, 不算失败, 但算已结束. 百分比 = (完成 + 失败 + 已取消) / 总数向下取整, 后继陆续派生使总数增长, 因此可能回落. 预计剩余按该组最近 10 分钟内最近 50 条结束的任务速率估算, 样本少于 3 条或最近一条已过去 max(120 秒, 3 个平均间隔) 时不给 (暂停 / 卡住). 缓存列 `status` (进行中 / 已结束) 由入队、worker 通知落地与读列表时校正; 列表筛选与排序不读它, 直接按组内有无排队 / 运行中任务判定.
- **整理等待放行**: `organize_waiting`: 没有独立的整理闸门状态, 按「组内有排队的整理任务, 且 worker 暂停或整理类型被闸门挡住 (`worker.held_types` 含 `organize`)」判定. **等审核** `awaiting_review`: 整理被身份审核 / 查重 / 系列文件夹审核拦下时 (整理任务以 DONE 结束、结果记 conflict), 审核行 (`identity_reviews` / `duplicate_reviews` / `series_folder_reviews` 的 `group_id` 列) 记下当时任务所在的组 (`stamp_group`), 按组聚合仍 `PENDING` 的审核数. 审核放行后建的整理 (三个 resolve 路由) 显式回到审核行记的组; 组已被清除时落回 `loose`.
- **组内任务**: `GET /task-groups/{id}/tasks` 默认 `view=films` (每部片一行): 隐藏刮削派生的后继 (整理等), 它们折进刮削行的后继计数; `view=all` 列出全部. 进行中 / 失败的排前.
- **按组清除**: `POST /task-groups/clear` **按任务清**: 删组内 `DONE` 与已取消的任务 (`include_failed` 时加其余失败的), 失败的 (默认) 与排队 / 运行中的原样留下, 组空了才删组行 (历史组、零散任务组同样按任务清, `loose` 行常驻). 先在一个写事务里算出可删集合与受保护集合, 再按 1500 条一批删 (每批一个写事务, 删除语句自带状态条件并重新核对), 绝不删排队 / 运行中的任务; 记录目录放线程里批量清, 不阻塞事件循环. 走与 `/tasks/batch` 删除相同的后裔保护 (Q38): 有集合外后裔的行留下, 响应按原因汇总 `skipped_status` (状态不符) / `skipped_pending_descendants` (后续未完成) / `skipped_failed_descendants` (后续有失败), `skipped_other_group_descendants` (后续都已完成但在组外, 如被别的组共享的任务; 不算失败), 并在 `groups` 里按组列出; `cleared` = 清空并删掉的组数 (常驻的零散任务组清空也不计), `skipped` = 仍有任务留下的组数. 共享的演员任务只计在首个组 (见上), 其他组清除时看不到它.
- **空组清理**: `task_groups` 用 `sqlite_autoincrement` (id 不复用, 审核行里残留的旧组号不会指到别的请求); `/tasks/batch` 删除与按组清除之后只清掉本次涉及的、没有任务的组行 (`prune_empty_task_groups(group_ids)`, `loose` 除外; 不扫全表, 免得误删刚建好、任务还没入队的新组).
- **整理去重 (Q07)**: 刮削 / 重刮在完成事务里建整理后继时, 若同一文件 (`media_file_ids` 有交集, 同库) 已有 `QUEUED` 的整理任务, 且旧任务也是自动整理 (载荷带 `skip_organized`, `library_id` / `path` / `write_nfo` / `copy_resources` / `prune_empty_dirs` 与新载荷一致) 时, 才复用它: 手动 / 批量提交与分类改名同步 (`nfo_field_sync`) 建的整理绝不被接管, 选项不一致也新建. 例外 (兼容 PR 62 之前建的旧队列): 旧载荷**没有** `skip_organized` 键 (缺键, 不是显式 `false`) 时, 只要它有来自 `SCRAPE` / `RESCRAPE` 父任务的入边 (`task_links`) 且上述选项与新载荷一致 (缺键按 `OrganizePayload` 缺省值比), 也视为旧版自动整理而复用; 无刮削父任务的 (手动提交) 与显式 `false` 的仍绝不复用. 复用即改挂到新的刮削父任务 (旧入边作废)、移到新组、载荷以新的为准 (文件范围并上旧的); 运行中的不复用. 自动整理后继带 `skip_organized=true`: 整理执行时对「已按当前结果整理过」 (`organized_media_file_ids`: 有 `DONE` 整理落盘过, 且该整理在最近一次 `DONE` 刮削完成**之后开始**——按开始而非结束比较, 刮削运行期间就开始的整理用的是旧元数据, 不算; 恢复流程 `app/resume.py` 同用此函数, 判定只会更严) 的文件跳过并计入结果的 `already_organized`; 源文件已不在的沿用原有清理 (计 `skipped`). 手动提交的整理不带该标志, 照常执行. 演员资料任务按 `actor_id` 去重 (互斥键), 不需额外处理.
  **单入口 (Q07 续)**: 其余所有直接提交整理的入口 (审核放行 `nfo_reviews` / `identity_reviews` / `duplicate_reviews` / `series_folder_reviews`、批量重裁 `review_retry`、片长核对放行补排 `handlers/duration_review.py` (`priority=-1`; 测试模式撤回排队或运行时不补排)、启动对账补整理 `handlers/file.py`) 统一走 `Repository.enqueue_organize(payload, group_id=...)` (`db/repos/tasks.py`), 不再直接 `create_task(ORGANIZE)`. 规则: 载荷带 `media_file_ids` 时, 其中已出现在某个 `QUEUED` 整理里、且那条整理的 `library_id` / `path` / `write_nfo` / `copy_resources` / `prune_empty_dirs` (缺键按 `OrganizePayload` 缺省; 不比 `skip_organized`: 它只跳过已整理过的文件, 对未整理的文件 `True` / `False` 的整理效果相同, 所以互相覆盖) 与本次一致的文件视为已覆盖: 全覆盖则不新建, 返回既有任务 (不改它的组与载荷); 部分覆盖只为剩下的文件新建一个任务; 选项不一致照常新建; `RUNNING` 不算覆盖; 按路径 / 整库的载荷 (无 `media_file_ids`) 直接新建. 查询与新建同在一个 `BEGIN IMMEDIATE` 事务里, 并发提交不会双建. 返回 `[(任务, 是否复用)]`; 各接口的 `organize_task_ids` 里复用的给既有任务 id. 分类改名同步 (`nfo_field_sync`) 的整理后继不走这里: 它们建在父任务的完成事务里 (`complete_task_with_followups`), 意图是「改名后重排」, 仍按上面的刮削后继规则 (只接管自动整理) 处理, 与手动 / 同步建的整理互不接管.
- **推送节流**: worker 在任务起止、以及入队 / 取消 (`Repository.set_group_notifier`, 运行时挂到当前 worker) 时只 `mark(group_id)`, `TaskGroupUpdateThrottle` 每 1.5 秒把期间变化的组合成一条 `task_group.updated` (`group_ids`) 广播, 同时校正这些组的缓存状态. 前端只在该事件 (与断线轮询) 时失效分组查询, 不随逐条 `task.*` 事件失效; 用户操作 (取消排队、恢复横幅的放弃 / 重新开始、提交弹窗、批量提交) 成功后前端主动 `invalidateTaskGroupQueries`. worker 排空 / 关停时 `aclose(flush=True)` 先把登记中的变化推出再关.

## REFRESH 组合开关

`RefreshPayload` 的 `scan` / `scrape` / `use_cache` 取值语义见 `handlers/models.py`; 落盘另交 ORGANIZE.

`add + remove` 只对扫描目录内的索引计算差集, 非递归时仅比较直属文件. 不允许将全部路径写入 SQL `IN` / `NOT IN`, 因为拆批会使 `NOT IN` 误判其它批的路径. 仅 `remove` 时逐条检查库内路径是否存在, 不遍历磁盘树. fan-out 使用 `list_media_files(..., limit=None)` 避免默认分页截断. 写入 `MediaFile.path`、按路径查找与计算差集均用 NFC, 磁盘访问经 `existing_disk_path`.

登记只读取文件状态; REFRESH 的 `add` 扫描更新存量大小, 读取失败保留已知值. 文件移动保留大小, API 改指则清空. 指纹仅在 SCRAPE 的可用来源需要且尚未记录时计算, 失败不阻断刮削. REFRESH 须指定库; 不入库的刮削经 `ScrapeSubmission` 的 by-number 路径执行.

## 站点级复用

SCRAPE **没有**「缓存命中即整体跳过爬取」的快速返回 — 完全不联网的纯整理由 ORGANIZE 承担. 它总是进入聚合, 但当 `CacheKind.metadata ∈ use_cache` 时把 `Metadata.raw` 作为 `cache` 传入, 请求某站前按 `cache_key` (`site` 或 `site:lang`) 查快照, 命中即还原并跳过爬虫调用, 未命中的站点按获取图请求. 不含 `metadata` 时全部站点强制重爬; 不含 `trans` 时跳过译文缓存读取 (仍写入), 见 [llm.md](llm.md). 复用与新结果统一写入 `fetched`; 写回时 (不论 `use_cache`) 以库内 `raw` 为基础按站点合并: 本次真正联网取到的站整份取代旧快照; **缓存命中的站库里的旧快照整份保留** (含 `_stale` 等 `_` 开头的内部键, 聚合产出的副本经 `model_dump` 会抹掉它们, 不能拿去覆盖); 本次没取到的站 (失败 / 查无此片 / 线索对不上 / 同号分不清 / 按前缀跳过 / 移出类型路由 / 未安装 / 禁用) 旧快照保留并标 `_stale` (见 [data-model.md](data-model.md) raw 一节). 全部站都失败、整任务提前返回时, 已存在条目的旧快照同样标 `_stale` (`Repository.mark_raw_stale`, 只写 `raw` 一列). 带 `_stale` 的快照缓存复用时照常可用 (它是最后一次取到的数据, 总好过没有), 但读库做证据的地方一律经 `aggregate/stale.py::current_sources` 滤掉它. 快照含非法字段时降级为正常 fetch.

## 字段级多源聚合

`aggregate` (`src/amane/aggregate/`) 先把优先级配置编译成**获取图** (`build_graph`), 再分两段执行 (`execute_graph`):

- **建图**: handler 先把 `content_routes[type]`、稀疏 `field_priority` (`preferred_fields` 里的字段先前置 `preferred_sites[type]`, `aggregate.anchor_priority`) 与稀疏 `field_blacklist` 编成每字段站点链 (见 [config.md](config.md)); `content_routes` 是该类型资格真值, 被全部字段黑名单的站不产生节点. 站点 + 语言唯一确定一个 `FetchNode` (`cache_key`); 站点在任一字段上需要语言时统一用带语言节点.
- **执行**: 未声明依赖的节点并发请求; 声明 `SourceTrait.NEEDS_PARTIAL` 的来源 (按来源目录的 `traits` 判定) 在第二段并发 (声明 `RESCUE` 的兜底来源另在第三段, 见下), 段间注入只读的前序聚合 (`partial_result`, 深拷贝, 内容见 [plugins.md](plugins.md)). 节点不因标量已满足而跳过. `crawlers` 映射是可用集合: 禁用插件 / 未安装第三方 / 构造失败都不在其中, 图节点直接跳过并沿链继续, 不调用 `invoke_source` (因此不会记成 unexpected).
- **取值**: 标量沿链取第一个非空值 (判定为真值, `0` / 空串 / 空列表都算空), 空值继续回退, 链上仍有未执行节点时中断该字段; 只有非空值写入 `field_sources`. 六个分类字段先按治理规则收敛再判空, 被剔除的取值不算命中 (多值字段整份剔除才回退, 见 [data-model.md](data-model.md)); 规则按本段候选名一次查出. 聚合类字段 (URL / score / extrafanart) 在全部请求结束后按该字段 `field_chains` 拼接, 不按返回先后排列; 某站未返回或该字段为空则跳过. 评分在这一步按来源 `score_max` 换成十分制, 因此同一份 `raw` 重新聚合即得归一值. 段间另按同一顺序为 `partial_result` 装配一次图片地址, 只取第一段节点. 标量可以全空: 只要有来源返回结果, 任务仍成功. 落库跳过锁定字段, 见 [data-model.md](data-model.md).
- **站级身份核对** (`aggregate/identity.py`, 纯函数): 网上各站互不核对身份, 某站把同番号的另一部片认成这部时, 它的值会混进来. 每段请求结束后 (第二段只核对新增站) 按**站**核对本次非空结果 (`r18dev` 的多个语言节点算一站: 演员取并集、标题取假名最多的节点; `local_nfo` 不参与): 每对站比日期 (取实体 / 配信 / 原值的日期集合, 任一对相差 <=60 天一致, 全部 >180 天冲突)、时长 (差 <=max(10 分钟, 较大值 10%) 一致)、演员 (归一后去括号别名, 有交集一致, 都非空无交集冲突)、标题 (去番号与末尾演员名; 两边假名占比都 >=20% 才比, 包含或字二元组 Dice >=0.5 一致, <0.15 冲突); 冲突 >=2 项为「不同片」, 一致 >=2 项且无冲突为「同一片」, 其余不确定. 主群怎么定:
  - **权威来源** (`AUTHORITATIVE_SITES`): 片商 / 发行方自己的数据——dmm (FANZA, 发行方登记)、r18dev (DMM 数据镜像)、official (片商官网)、mgstage (MGS 自营)、prestige (官网, 逐档核对品番), 无码与素人的出品方站点 caribbeancom / 10musume / heyzo / fc2 / kin8 / c0930 / h0930 / h4610. giga (搜索取首条不核对品番)、faleno / dahlia 与按番号前缀路由的片商官网 (同号撞片时会返回自家另一部)、1pondo / pacopacomama / muramura (下划线番号同格式常撞号) 不算权威, 与聚合站一起按多数投票. 聚合 / 索引站 (javbus、javdb、javlibrary、avbase、airav、jav321、freejavbt、xcity、getchu 等) 靠收录, 可能认错片, 不算.
  - **有权威来源有结果**: 权威之间彼此一致 (或比不出) 时, 它们加上与之同一片的聚合站为主群; 聚合站与主群里 >= max(1, 有数据的站点组数一半) 个站点组判为「不同片」(按 `site_group` 计票, dmm 与 r18dev 只算一票)且至少与一个权威成员判为不同片, 就**确定排除**. 权威之间判为「不同片」时不排除任何站, 只记存疑.
  - **没有权威来源**: 「同一片」边并查集成群; 多数群严格大于其它群、且不会排掉受保护的站时, 排除少数站; 平票或会排掉受保护的站时不排除, 只记存疑. 受保护的站 (`identity.protected_first_site`) 是路由里第一个既不是按番号前缀路由的片商站、也不是同格式撞号站 (1pondo / pacopacomama / muramura) 的有结果站; 没有这样的站时不保护, 平票则不排除任何站. 第二段新站只和第一段已定的主群比 (无权威锚时主群只有一站, 或新站是路由第一站, 也只记存疑); 第一段没能定下主群时第二段不再排除.
  - **第二段权威站裁定**: 第一段只有一个权威站作锚、而将被排除的聚合站有 >=2 站彼此同一片时, 这群站先记存疑并推迟 (`ExecutionState.deferred`), 第一段冻结. 第二段新来的权威站 (如 official) 与锚判为同一片 → 推迟的站转为确定排除; 判为不同片 → 第一段所有确定排除一并撤销为存疑 (`_reopen_exclusions`, 与 M3「第二段权威站与锚定主群冲突」同一处理). 有撤销或转排除时清空已定结果, 按新的 `usable` 重新取值. official 也按番号前缀 / 片商名路由, 撞号时可能返回自家另一部, 但它只在第二段, 只能造成存疑、撤销或确认唯一的锚, 所以仍算权威.
  - 确定排除的节点记在 `ExecutionState.excluded`, 取值一律经 `ExecutionState.usable` (排除后的视图, 排除的节点按空结果处理): 标量、发行日、图片 / 剧照 / 评分 / 来源链接 / 外部 ID、演员性别与规则候选名都不含它. 被排除站的快照**留在库里**并打内部键 `_identity: {state: excluded, at, …}` (`aggregate/stale.py::identity_mark`; 与 `_stale` / `_rescue` 同类, 不是 `MediaMetadata` 字段): 它们不进 `AggregateResult.raw` 而放进 `identity_raw`, 由 handler 落库时合并回 `raw`, 不再用 `drop_raw_sites` 删 (repo 参数保留, 现无调用方). 读库当证据的地方经 `current_sources` 同样跳过带 `_identity` 的快照 (旧 NFO 比对、审核页各来源值、手动选来源 `aggregate/merge.py`、完整性 / 分类统计 SQL 的 `$._identity IS NULL`、标签译名都不会把错片带回来), `evidence_raw` 也跳过; 缓存复用 `retry_decision` 对带 `_identity` 的快照返回 `refetch` (它可能属于另一部片, 下次重刮要重新请求, 重新判定后标记随之更新或消失). 旧 NFO 窄化重聚合 (`_import_legacy_nfo`) 的投票用全部快照 (含被排除与定不下的站, `vote_sources`), 它们正是「与旧 NFO 不一致」的那一票. 与数据三层第 0 期 (PR 124, W3「覆盖、删除前先归档」) 兼容: 本机制不再删旧快照, 第 0 期合入后只需让覆盖路径先归档. 被排除站的比对值留在 `excluded_sources` (刮削任务结果同名字段, 任务详情显示「已排除」). 存疑的站 (`identity_disputes` / 任务结果 `disputed_sources`) 取值与 `raw` 照旧, 只记身份待审 (`DifferenceReason.SOURCE_CONFLICT`, 差异行带 `site`).
  - **用户文件证据** (`FileWitness`, `aggregate/identity.py`; handler 侧 `handlers/file_witness.py::build_file_witness`): 站与站之间互相核对时, 用户自己的文件也算一个证据来源: 文件旁 (没有则库里未标旧的 `local_nfo` 快照, 再没有则手改锁定的字段) 的旧 NFO 视图, 加条目已绑定文件的时长 (不带文件的重刮也用绑定文件, `ScrapeHandler._bound_file`). 判定表 (`judge_sites(witness=…)`, 与站点判为「不同片」的叫对立站, 与它同片的叫支持站, 按站点组 `site_group` 计组, dmm 与 r18dev 算一组): 强度 USER (判为「不是这部」的身份待审被用户确认且当时标题与演员来源为 `local_nfo`: 整份视图; 手改锁: 只有手改的字段, 见下; 信任用户, 不看文件时长) 与 FILE (旧 NFO 片长与文件时长吻合、对立站的片长与文件相差很远) 直接排除对立站, 不需要站点多数, 也不留待审; NFO (只有旧 NFO): 支持组 >= 2 且多于对立组 → `VOTE` 推翻锚、排除对立站并留 `witness_override` 待审; 对立组 >= 2 且多于支持组 → `DISCREDITED`, 旧 NFO 不作判据, 照现行规则; 其余 → `HELD`. **held**: 定不下时对立站不排除也不给任何字段供值 (`ExecutionState.held`, `usable` 一并剔除, 不进共演补充 `_front_sources`), 快照留在 `raw` 并打 `_identity: {state: held}`; 出待审 `witness_conflict` (`DifferenceReason.WITNESS_CONFLICT`, 站级原因, 靠已有身份待审门卡挡整理). 没站可取的字段回退到旧 NFO 的值 (来源记 `local_nfo`, `apply_witness_fallback`); 库里原值来自对立站的不留, 不是的保留. 第二段权威站不撤销证据已定的排除. 被排除站的差异行带 `basis: file_witness`. 只提供一部分维度的旧 NFO (如 FNS-004 只有演员写错) 判不成不同片, 不触发. **手改锁**: 手改并锁定的身份字段以手改值为准覆盖到旧 NFO 视图上 (手改值与旧 NFO 已判为不同片时只用手改值, 旧 NFO 的其余维度一并不用). 强度 USER 只给手改字段组成的子视图 (`FileWitness.user_view`): 与它判为不同片的站按 USER 排除 (差异行也只列手改字段); 旧 NFO 的其余字段 (`view`) 仍按强度 NFO 走判定表. 只改了标题 (或只改发行日) 时, 旧 NFO 里没被碰过的演员、片长不能借手改锁去排除站点; 手改值与对立站一致、毫无冲突 (用户本人把旧 NFO 改成了站点的值) → `DISCREDITED`. **带文件读旧 NFO 的主路径也 held**: 证据定不下 (HELD) 时, 先在不带证据的全站重聚合 (`ScrapeHandler._try_release_held`, 只用本次刚拿到的快照) 上跑一遍旧 NFO 导入的「是不是这部」判定 (试判, 不窄化). 三条都满足才采用这次重聚合、解除 held: held 的站在重聚合里没被排除或记存疑; 重聚合的标题 (没有时演员) 取自 held 的站点组 (大模型比的就是对立组那部片); 差别很大、大模型明确答了「是同一部」且把握够 (`ImportOutcome.identity_confirmed`; 差别不大没问的不算). 否则保持 held (另一部片的值不进库), 再在扣掉 held 站的结果上导入一次: 带着试判的答复 (`JudgeMemo`), 不再问身份、身份结论沿用试判的, 两边值都没变的字段裁决也沿用; 这一次若按试判的「不是」窄化到与旧 NFO 一致的站, held 与证据判定一并清掉, held 的站转为排除 (身份结论是窄化后重判的, 带 `narrowed`). `evidence_raw` 保留 held 的快照给这一步比对 (被排除的不保留). **路由最前组作锚**: 权威站分属多组、组与组之间比不出结论 (既无互证也没判为不同片) 时, 退回单锚模式, 用路由最前的那组作锚并保留扎堆保险, 不再整批不定. **`_identity` 与 `_stale` 同在且仍在失败冷却期**: `retry_decision` 返回 `skip`, 不发请求也不复用这份快照, 本次当空; 任务摘要里这个站记 `failed`、不带失败原因, 说明写「站点跳过 (_identity+冷却)」(`engine.SKIPPED_IDENTITY_COOLING_DETAIL`), 不算「确定没有」. 演员 `_fetch_site` 同样处理 (演员快照现在不会带 `_identity`, 只是防御). `unmask` 的对照文本 (`field_sources_text`)、标签还原 (`source_tags`)、`facet_dedup_reviews` 的来源查询一律跳过带 `_identity` 的快照. 窄化重聚合的「几个站与旧 NFO 一致」按独立站点组计数 (`actor_merge.independent_count`). 没绑文件的片证据定不下时只留在任务结果 (`held_sources` / `witness`), 身份待审按文件挂, 没有文件可挂; 等 `film_identity_records` 再记. **手改值纠正旧 NFO** (`DISCREDITED`) 排在文件时长印证 (`FILE`) 之后: 手改值与对立站一致、且与旧 NFO 原值 (`FileWitness.original_view`) 不同——标题或演员改了, 或发行日 / 片长至少两维改了——才算; 只锁了没变的值或只挪了几天、几分钟不算, 文件时长优先. **解除 held** 的门槛是身份答复把握 >= `max(nfo_import.min_confidence, 0.8)` (`RELEASE_MIN_CONFIDENCE`). 解除后 (大模型确认, 或用户在待审上点「是网上那部」, 见 `Repository.release_held_snapshots`; 用户那条路连被排除的站一并放行, 撤销见 `clear_released_snapshots` 与动作 `undo`) 这些站的快照改记 `_identity: {state: released, at, reason, fp}`: 它是记录, 不再算「带标记」(`is_identity_marked` 为假, 站点数据照常当证据, SQL 过滤也放行). `fp` 是放行时这个站内容的指纹 (日期、片长、演员比对键、标题核归一后的哈希, `identity.view_fingerprint`); `build_file_witness` 读到 released 填 `FileWitness.released` (站名 → 指纹), 指纹与这次取到的内容相同的站不算对立方、也不被证据排除, 别的站 (没记过的新站、内容改版的站) 照常比对, 不再整份作废旧 NFO. 重新取到数据时记录随快照带过去, 但只在指纹仍相同时 (`ScrapeHandler._carry_released`). 审核页三个动作各管各的: 「是旧 NFO 那部」(`IdentityResolution.NFO`) 是用户本人的判断, `build_file_witness` 据此给 USER 强度; 「是网上那部」(`ONLINE`) 写放行记录并覆盖掉前一个选择; 「只放行整理」(`CONFIRMED`, 即 `same`) 不改任何身份判定. 窄化后重新比对 (`reuse_identity=False`) 差别仍大时重新问身份, 不沿用试判的答复. `film_identity_records` 表 (第二层的「这份文件是哪部片」记录) 第二期再建, 本期不加迁移.
  - 身份待审合并 (`handlers/identity.py::update_identity`): 有旧 NFO 的刮削, 旧 NFO 部分按本次结论整体替换, 与站级存疑合并, 任一有就搁置; 没有旧 NFO 的刮削保留已有待审里旧 NFO 的原因、差异行与判定, 只替换站级部分, 站级没有结论了也只去掉那一部分. 上次标出的站这次没抓到 (不在 `sites_queried` 或在 `failed`) 时无从判断是否已解决, 沿用上次的差异行. 重试大模型判定 (`review_retry`) 滤掉站级行只重判旧 NFO 部分, 结算时保留站级行; 只有站级原因的待审只能重刮.
- **兜底第三段** (`SourceTrait.RESCUE`, `aggregate/rescue.py` + `engine._guarded_rescue` / `_collect_rescue` / `_adopt_rescue`): 兜底来源不进字段链, 前两段与字段装配结束后才可能请求. **触发** (任一): 标题链上第一个权威来源 (`AUTHORITATIVE_SITES`; 路由顺序) 本次没有结果 (含被身份核对排除); 或聚合后简介、竖版封面、缩略图、剧照、演员任一为空 (演员「空」= 没有非男优; 判断前先借各站性别); 都不满足不发任何请求. **全部**适用的兜底来源都请求 (不再「前一个补齐就停」, 采用前要互证); 每站只在它的允许字段 (来源声明的 `rescue_fields` 减去 `field_blacklist` 里列了该站的字段、减去条目锁定字段, 由 handler 算好传入) 里至少一个当前为空时才请求, 否则记成已处理空结果; 请求阶段每站限时 180 秒 (不含门前排队, 见下; 到时记 warning, 超时的站在结果里记 `timeout`; 已通过核对的结果仍进入采用阶段); 每请求完一站 `on_progress` 报一次 (message `rescue`); `SourceError(NOT_FOUND)` 不进 `failed` (存档站要限速), 请求前先过 `accepts` (不适用的记成已处理空结果, 不进 `failed` / `sites_queried`), 并拿到前两段已定值 (`partial_result`). **采用**: 结果与前两段主群 (`state.main_sites`; 没有主群或身份未定时改用已定值的标量合成一个参照视图; 身份存疑 `state.disputed` 里的权威站视图也加入参照, 与任何一个冲突就丢弃) 各站比日期 / 时长 / 演员 / 标题 (`identity.compare_views`, 维度与容差同站级核对), 一致维度的并集 >= 2 个且没有任何冲突维度才算同一片 (`rescue.judge_rescue`); 有冲突 (哪怕一个维度) 或一致不足两个 (比不出) 都丢弃: 记 warning 日志, 写入任务结果的 `excluded_sources` (带 `reason`: `rescue_conflict` / `rescue_unsure` / `rescue_no_reference`, `needs_review` 恒为假, 不进审核), 快照不进 `raw` (保存时同样删掉旧快照). **补值**只补空, 且只补该站允许的字段: 标量借 `_resolve_scalars` (已有 `field_sources` 的字段跳过, 分类字段照常过治理规则, 来源标站名), 竖版封面 / 缩略图 / 剧照只在整项为空时补 (剧照按站键存); 演员只补非男优: 名单为空时整份采用 (`field_sources[actors]` 记兜底键), 只有男优时接在原名单后 (按 `gender_key` 去重, `field_sources` 不变, 补入的人记进 `actor_sources`); 采用的结果写进 `raw` (键为来源名), 快照复用与其它来源一致. 兜底来源不是权威来源, 不参与权威锚, 不会导致排除别的站; 兜底整段任何异常只记日志, 前两段的取值不受影响. **请求与顺序**: 各站并发取回 (各自仍受主机门限速, 批量刮削时门前排队不会把串行的总时限耗光), 每个站的取回限时 180 秒 (`RESCUE_TIMEOUT`), **不含**在跨任务共享的主机门 (存档门按 web client 共享、每 4 秒一次) 前排队的时间: 每站各有自己的 `QueueClock` (`crawlers/queue_clock.py`, 创建取回子任务前 `bind_queue_clock`), 截止时刻 = 起点 + 180 秒 + 该站已排队的时间, 所以批量刮削时排在后面的站不会因为等别人而超时; 排队另有上限 (存档请求单次 600 秒、每站累计 900 秒, 见 crawlers.md), 超了该站记 `timeout` / `reason=queue_timeout` (最终失败确实是排队超限才标; 存档门限速冷却记 `failed` / `cooldown`) (取回自己超过 180 秒记 `timeout` / `fetch_timeout`), 排过队的站在 `rescue_report` 里带 `queue_seconds`; 每个站取回就报一次进度; 外层任务被取消或超时时未完成的取回子任务一律取消并回收, 不用 TaskGroup 以免一个站的异常连带取消别的站); 取回后按 `rescue_routes` 顺序依次做身份核对. 参照里没有任何可比数据 (前两段完全没有结果) 时一个站都不请求, `rescue_report` 记 `skipped` / `no_reference`; 被番号前缀路由跳过的权威站不算「没结果」(`primary_missing(skipped=...)`). 各站按自己能解析出的字段声明 `rescue_fields`, 补不了缺项的站不请求. **借性别**只用前两段的来源加上真补了演员的兜底来源 (`engine._gender_sources`), 通过核对但没被采用的兜底结果不借性别; 判身份时 `known_male_keys` 也只用前两段与当前站自己. **规则表**在候选之间传递 (`_fill_from_rescue` 返回更新后的规则表). 本次实际请求的兜底站的 `raw` 快照带 `_rescue` 标记 (`rescue.RESCUE_MARK` / `is_rescue_snapshot`), 证据过滤、旧 NFO 比对、审核重试据此判断而不靠站名清单 (旧快照仍按内置站名清单); 兜底站的演员证据只留最终名单里出现的名字 (`evidence_raw(final_actors=...)`). 旧 NFO 窄化重聚合后兜底字段随之消失, `rescue_report` 里原先「采用」的站改记 `unused` / `narrowed`.
**共演补充** (Q142; `scraping.costar_supplement`, 默认开; `actor_merge.find_extra_costars` + `rescue.judge_costar` + `engine._supplement_costars`): 名单已经有非男优时第三段原先不会补演员, 漏掉的共演没有补救. **触发**: 前两段演员字段链上的来源 (`engine._front_sources`: 只取 `graph.field_chains[actors]` 的节点, 被 `field_blacklist[actors]` 排除的站不投票; 旧 NFO 不算) 里有人列了不在最终名单里的非男共演 (`engine._costar_gap`), 或名单只有一个独立来源 (站点组) 撑着 (没有第二个来源能对出漏的人; 开发库约 6%) 时加触发原因 `costar_gap`, 且把演员加进各兜底站的待补字段 (只因它触发时待补字段只有演员). **只因共演缺口触发时不查网页存档站** (`wayback_dmm` / `wayback_official`, 报告里记 `skipped: costar_archive`): 存档里的 DMM 旧页与 dmm 同源 (不增加独立站点组), 存档门每 4 秒一次, 批量刮削会排长队; 其余触发原因 (空字段) 下存档站照旧. **候选 = 真多出来的人** (`actor_merge._vote_extras`, 与主合并 `_cross_validate` 同一套分组): 各站点组里与「没对上的名单人数」一一对应的差异当改名 / 别名 (`_pick_renamed`, 如 dmm 写 木下ひまり、别的站写 花沢ひまり), 不当候选; 资格只看主选名单 (与名单一个人都不共有的来源当误配), 不随补入传递. **同一人比对** (`actor_merge._LinkedMatcher`): 写法、括号别名 (任一来源里出现过 `X（Y）` 就把 Y 认作 X, 可传递)、繁简异体 (`utils/name_key.match_key`)、演员库实体 id; 男优 (任一来源或演员库标男) 不补. **演员库查询** (`facets.actor_entities_with_ambiguity`): 展示名命中与别名命中的实体合起来算, 若互为别名 (连成一个整体, 如 Nia 是 A 的展示名、又是 B=伊東める 的别名) 就是同一人, 给全部 id; 互不相干的多个实体是同名异人, 不给 id、记 `ambiguous`. **出错不拖累第三段**: 共演缺口的检查 (`_costar_gap` / `_approved_missing`) 出错只记日志并当作没有缺口, 第三段按别的触发原因照常进行; 补充本身 (`_supplement_costars`) 也单独兜住. **判定** (`_supplement_costars`; 只在 `costar_gap` 触发、且第三段真的请求过兜底站 (或有用户采纳的名字) 时才跑, 单靠前两段不补人, 那归主合并管; 名单已靠兜底补过 (`rescue_field_sources[actors]`) 或演员字段被锁定 (处理器里关掉, 不写任何记录) 时不跑): 独立来源数 = 站点组数 (`site_group`: dmm、r18dev 与存档里的 DMM 旧页 `wayback_dmm` 一组, 官网与 `wayback_official` 一组, 同一网站的演员资料来源与影片来源一组 (`sougouwiki` 与 `sougouwiki_film`, `minnano` 与 `minnano_film`; avbase / javdb / theporndb 两边同名), 同站各语言一组); 至少 2 组、其中至少一组是兜底来源、名字不是同名多人、且身份核对 (`costar_records` 仓库的 `costar_identity_check`, 接 Q108: 命中演员的 `actor_identity_records` 与演员页作品列表) 没判 suspect/foreign 的补进名单末尾 (`_apply_rescue_actors`); 只有 1 组的记待审 `single_source`, 同名多人记 `identity_ambiguous` (优先于来源数), 身份核对只有 suspect/foreign 没有 accepted 的记 `identity_suspect` (accepted 站作品列表含本片番号算身份对上; 没记录不阻断); 用户采纳过的 (`approved_costars`) 来源里有他就直接补, 不再要求两组. **记录** (第二层): 每人一条 `CostarEntry` 进任务结果 `costars`, 刮削写库后整组替换 `costar_records` (`db.models.CostarRecord`; 各来源原始名单仍在 `Metadata.raw`). 用户的决定 (`revoked` 撤回 / `adopted` + `reason=approved` 采纳) 保留, 不被整组替换冲掉. **撤回**: 之后重刮 `suppressed_costars` 让聚合不再补这个人 (兜底补充与 `_resolve_actors` 补进的都去掉, 按演员库同一人比对, 不只比名字; 主选名单里的人不动), 也不再进待审; 撤销撤回 (`POST /costars/{id}/unrevoke`) 删掉该行, 下次重刮按规则重判. **待审出口**: 没有另起审核表 (`nfo_field_reviews` 绑旧 NFO 导入, `actor_field_reviews` 是演员层字段取值, `identity_reviews` 是文件身份, 都不合用), 待审就是 `costar_records` 里 `status=pending` 的行; 跨片列表 `GET /costars?status=pending` 与「审核」页的「共演补充」标签页 (采纳 / 驳回 / 撤销撤回), 采纳后下次重刮补进名单. **采纳后重刮**: 名单里还缺用户采纳过的人本身就是一种触发 (`costar_gap`, 此时存档站也照常请求, 他可能就是从存档来源采纳的), 来源里有他就补进名单 (`reason=approved`); 这次各来源都找不到他时记 `source_gone` (采纳后来源已无, 审核页照实显示, 不写「已补入」), 来源再列他时回到 `adopted`. 同一人换了写法不新增采纳行 (按同一人比对). **括号别名设防** (`_LinkedMatcher`): 括号里是注记 (数字 / 年龄、「仮名」「素人」「別名義」之类, 或只有 1 个字符; 两个字的艺名如 `葵つかさ（葵司）` 的 葵司 照常算, `is_alias_note`) 的不拿来连人, 共演记录按同一人去重 (`db/repos/costars._same_person`) 用同一口径; 同一份来源名单里的两个人任何情况下都不会被连成一个 (两人共用的括号别名、实体 id 一律不用来连). 同一个人在一份名单里出现两种写法 (名字本身的比较键相同: `波多野結衣` / `波多野结衣`, `成瀬 心美` / `成瀬心美`, `Nia` / `Nia（伊東める）`) 算一个人, 不触发上面的限制; 一个写法自己的比较键永远保留, 至少能和自己对上. 「是不是用户采纳过的那个人」「采纳过的人在不在名单里」也按这套口径比 (`actor_merge.costar_matcher`). **身份核对 confirmed**: `judge_costar` 里, 演员库中这个人在某站 accepted 且该站演员页作品列表有本片, 而该站不在已列他的站点组里, 就多算一个独立来源 (一组列了 + confirmed 即补入, `reason=identity_confirmed`); 同站的不算 (演员资料站按上面的 `site_group` 归到对应的影片站组: sougouwiki 演员页与 `sougouwiki_film` 的结果是同一个 wiki, 不算两个来源). 目前演员库里身份核对的数据还很少, 实际起作用的主要是「同名多人」(`identity_ambiguous`). **对主合并的影响 (`handlers/scrape._load_actor_identity` 改用 `actor_entities_with_ambiguity`)**: 展示名命中与别名命中的实体现在合起来算, 互为别名的两个实体当同一人 (给全部 id), 以前是展示名命中优先、只取那一个; 主合并 (`merge_actor_lists`) 用同一份身份表, 所以个别影片的主合并结果可能随之变化 (开发库全量只读重算 1176 部, 只有 MIAE-303 变化: 按库里快照的顺序 (javlibrary、javbus、旧 NFO) 或 dmm 在前、旧 NFO 在最后的链序, 主合并多出 浅田結梨; 只有旧 NFO 排在最前时不变. 原因: 本多なつめ 在演员库是 宇佐美みか 与 渚ひまわり 两个实体的别名, 这两个实体互为别名 (连成一人), 以前不给 id, 现在给两个 id, 于是 javlibrary 的 本多なつめ 与 javbus 的 宇佐美みか 对上, 旧 NFO 名单 (宇佐美みか、夢乃美咲、浅田結梨) 成了现名单的超集, 按主合并原有的超集规则单凭旧 NFO 补进 浅田結梨). 这次没有改主合并 (旧 NFO 能单独当超集补人是原有规则, 与共演补充里「旧 NFO 不算独立来源」的口径不一致, 另行处理). 关闭设置后名单不空时不再核实.
**演员维度的口径**: 身份核对里演员只比非男优 (`rescue._non_male_view`; 性别先跨站借, `known_male_keys`). 参照里只有男优或没有演员时, 演员维度既不算冲突也不算一致 (靠日期 / 时长 / 标题至少两维); 双方都有非男优名单且完全不相交才算演员冲突. 后请求的站的参照 = 主群 + 存疑权威站 + 前面已通过的兜底结果 (前面兜底结果的演员不参与比较, 兜底站之间的演员矛盾由下面的互证处理). **互证与采用** (`engine._collect_rescue` 请求并核对、`_adopt_rescue` 采用; 纯函数 `rescue.choose_scalar` / `consensus_actors`): 通过核对的结果收进候选, 请求全部结束后再逐字段采用. 演员: 有 >= 2 个来源给出非男优名单时只取至少两源都有的名字 (按 `gender_key`, 顺序按首次出现), 没有交集就都不采用并记 `actors_contradict`; 只有 1 个来源则采用并记 `single_source`. 标量 (日期 / 时长 / 标题 / 简介 / 系列 / 片商 / 发行商 / 导演等): 有两个以上来源一致就采用靠前的一个 (一致的来源都记进 `rescue_fields`), 全不一致取 `rescue_routes` 里最靠前的并记 `field_disagreement`; 另有一个多数簇时采多数簇 (扩展: 多数优先于顺序); 只有一个来源记 `single_source`; 标签不做一致判断. 竖版封面 / 缩略图 / 剧照 照旧整项为空才补, 取第一个有的, 不表决. 任务结果带 `rescue_report` (每站 `status`: accepted / unused / discarded / not_found / failed / skipped / timeout, 以及 `reason`、`fields`、`queue_seconds`)、`rescue_fields` (字段 → 贡献来源) 与 `rescue_notes` (上面三种提示, 带各站原值), 前端在任务结果面板里显示. **证据规则**: 兜底站没被采用的字段不当「各站互相印证」的证据: `aggregate/rescue.py::evidence_raw` 把兜底站快照裁成只剩被采用的字段; `unmask.field_sources_text` / `unmask_tags.source_tags` 跳过兜底键, `split_sites_by_nfo` 的调用方 (`handlers/scrape.py`、`handlers/review_retry.py`) 不让兜底站计票, `_judge_against_nfo` 与审核重试用 `evidence_raw`. `AggregateResult.rescue_sources` / `rescue_accepted` 写进任务结果; `field_priority` 里的兜底站被忽略.
- **字段级比对 (只记录)**: 聚合末尾对发行日 (实体优先口径, 容差同上 60 天)、时长 (容差 `RUNTIME_TOLERANCE_MINUTES`, 2 分钟, 比站级核对的容差严, 否则 138 对 135 分这类差异记不出来)、导演、系列、片商、发行商、演员, 若链首取值站之外未被排除的站里有 >=2 站彼此一致却与取值不一致, 记入 `field_disagreements` (`aggregate/disagreement.py`): 取值站与值、多数的值与站、各站原值. 不改任何取值, 不进审核; 时长一项留给实际片长核对对接.
- **打码还原** (`aggregate/unmask.py`, 纯函数; 设置段 `unmask`): 来源站把敏感字词打码 (●○〇◯×* 等, 2020 年起 DMM 尤甚). 刮削在旧 NFO 导入之后、翻译之前就地改写标题、系列、简介的日文原文 (已是中文的值不动), 译文因此按还原后的原文出. 旧 NFO 的中文简介带打码时, 导入按网上日文简介能否还原决定改用网上重译还是留待人工 (见 [llm.md](llm.md) 带打码的旧 NFO 简介). 每处打码依次判定: ① `raw` 里其他来源在同一位置的明文, 须通配一致 (两侧最近的相同片段之间等长、未打码的字逐字相同), 片商改写过的不算; 整体相似度够, 或较短一方 (官网常只给主标题) 大半对得上才对齐; 原值有假名时只认有假名的来源 (javdb 的中文标题不算); 本值自己的来源与 `local_nfo` 不当来源 (MDCx 的完整写法是它按字典补的); 来源之间写法不一进审核. ② 词表 (`data/unmask_lexicon.json`, 按 r18dev 全库标题统计: 明文几乎绝迹、大量以打码出现的词; 分站点打码与片商伏字两类) 里只有一个词能填. 词表补字只认 r18dev 全库标题里出现够 `MIN_ATTESTED` (3) 部的打码样式 (词表的 `attested`: 词里打码的字写成 ● 的样式 → 部数, 增删词或改了 `count_attested` 的判定后都要用 `scripts/unmask_attest.py` 从 r18dev 库重算: 12-10 发现第一期之后规则改过而没重算, 40 个样式的部数对不上): 「妖●」全库没出现过, 「妖●な人妻」不拿妖精来填; 只露出与打码同样多的字、又盖不住打码紧挨的任何汉字的词也不填 (「妖●な」不是幼な), 都进审核. ③ 几个词能填时按 (盖住打码两侧紧邻汉字的个数, 露出字数) 取最高. ④ 「強●」按右侧上下文分強姦 / 強制 (右侧只是标点或句末时按強姦, 但左边是「アクメ」这类常接強制的词时两头不一, 进审核). 其余进审核, 原文不动. 涉及未成年的词 (词表 `minor`: 中学生、JK、ロリ 等) 默认和别的词一样按依据还原, 只有多个词能填 (J● 可以是 JK / JC / JS) 时才进审核 (用户 12-10: 只有可能有多种意思、定不下时才人工审); 关闭 `unmask.minor_words` 时不论依据 (来源明文也算) 都不自动填, 进审核并预选那个字: 它们会进整理后的文件夹名和 Emby. 不还原的: 词表里没有的伏字 (人名、品牌、片商留的 ○○ 空位)、紧挨数字的、两侧都不是字的、词跨空白的; × 与 * 多半是分隔符或品牌名, 只认落在词中间的; 两侧都是片假名时不补汉字 (左邻是假名助词的除外); 英文缩写紧挨别的字母时不填 (「F●CK」不是 JC). 词表要收全同形的词才不会填错 (「●っ払う」是酔っ払, 不是犯っ; 「ハ○撮り」是ハメ撮り, 不是盗撮), 增删词后用 r18dev 全库标题核对. 取值来自旧 NFO 时, 先按别的来源找出 MDCx 补过字的位置 (别的来源在那里打码) 重新打码再判定: 能定的换成判定的字 (「強制魔」实为強姦魔), 定不了的沿用 NFO 的字, 有候选的进审核并预选它, 没有候选的记为 `legacy`. 每部每字段的判定、依据 (来源与分级、词、候选、建议、词表补字的样式在 r18dev 出现的部数) 与待审处数存 `unmask_records`, 连同判定时的词表版本 (`lexicon_version`, 词表文件摘要: 词表改了据此找出按旧词表算的记录重算; 来源快照 `raw` 从不改写, 重算只需快照与记录里的原文) (只追加: 重刮再判时这部原有的当前行标 `superseded_at`、新结果另起一行, 与当前行完全相同的不重复写; 每行带 `created_at`、原文哈希 `original_hash` 与代码版本 `code_version`, 代码版本只经 `db/repos/unmask.py::record_code_version` 取; 部分唯一索引 `uq_unmask_records_current` 保证每部每字段至多一条当前行; 只看当前判定的查询 (列表、待审计数、审核页) 都从 `current_unmask_records()` 起, `list_unmask_history` 给全部; `code_version` 也算进「相同」, 所以每次发版后重刮会给每部各追加一份; 锁定字段不留), 形状见 `FieldUnmask`. 关闭 `unmask.enabled` 时不还原, 重刮把当前记录标为已取代.
- **打码还原不了时换来源** (`aggregate/unmask.py::swap_masked_sources`, 在 `_unmask` 之后): 标题或简介仍有待审的打码位、或值里仍有打码时, 沿该字段站点链 (`field_source_key` 对齐多语言快照键, 剔除被站级身份核对排除的站) 取第一个快照字段非空、无打码且通过 `aggregate.acceptable_text` (乱码与日文目标语言判据) 的来源, 改写取值与 `field_sources`, 并从还原判定里去掉该字段 (`record_unmask` 随之作废旧记录, 不留指向旧文本的待审项), 任务结果 `warnings` 记原来源与新来源. 找不到干净来源则原样保留; 值取自 `local_nfo` 的字段与系列 (经治理规则收敛) 不换; 不做多数投票换值.
- **补回被删的敏感类别** (`aggregate/unmask_tags.py`, 纯函数; 设置 `unmask.tags`): 2020 年起 DMM 日文分类整词不给 レイプ、輪姦、痴漢、調教、催眠、泥酔 (r18dev `derived_category` 里这几类没有日文名, 只剩英文 Reluctant、G*******g、Groping、Training、H*******m、D***k Girl, 种子把它们映射到 JavLibrary 类别). 哪几类由词表 `censored_genres` 定 (每组是同一回事的几个类别代码, 如 レイプ / 強姦). 刮削在打码还原之后、类别收敛之前: 标签缺某组类别时看 `raw` 里别的来源 (标签自己的来源与 `local_nfo` 不算; 同一站的变体只算一票) 给没给, 类别判定走 `GenreCanonService.codes` (只查映射, 不翻译). 片商官网、DMM 系 (DMM、r18dev、MGS) 自己的类别或收录站给了就补上证据最强那个来源的原写法, 之后照常收敛成类别名; 只有一个收录站给的也补 (证据少不算多种意思, 用户 12-10), 分级记 `archive_single`, 以后可按来源撤回. 判定与依据存 `unmask_records` 里 `field=tags` 的一行 (原文 / 结果是换行分隔的标签, `spans` 每项是 `TagRestoreItem`: 类别、补没补、写法、分级、各来源写法), 锁定字段不留. tags 被锁 (旧 NFO 导入的片都锁了) 时刮削补不进库, 已刮影片由离线补救处理.

## TaskHandler 契约

`src/amane/handlers/protocol.py::TaskHandler[P, R]` 用泛型固定 payload / result 类型. 入队 `model_dump(mode="json")` 序列化为 JSON, 出队 `model_validate(raw)` 还原并校验; payload 字段带默认值时旧 task 出队不会 KeyError, 字段约束 (range / enum) 在反序列化阶段拒绝并直接 `fail_task`.

**约束**: 不允许重命名已持久化的 payload 字段, 否则队列中的旧 dict 无法还原; 新增字段必须带默认值.

结果侧: 每个结果模型自带 `type` 字面量, 单条任务的结果按该字段判别 (联合定义在 `api/models/tasks.py`, 前端按 `result.type` 收窄). 结果由本进程按同一模型写入, 读不出来时不迁移也不猜字段: 详情响应里置空 (列表形状见 [api.md](api.md)). 落库前统一经 `TaskResult.as_dict` 按 JSON 模式 dump, 字段取值必须能被 JSON 模式 dump; dict 载荷不做转换, 须自带 JSON 原生值. 失败任务同样落库载荷 (`fail_task` / `fail_running_task` 都接 `result`): 刮削与演员刮削攒下站点明细后失败时带上它, 崩溃与取消由 `TaskHandler.failure_result` 补交 (含站点已上报而调度顺序尚未写入的抓取阶段); 取消落在 `handle()` 之外 (首次调度前, 或信号量等待 / `Recorder.begin` 期间 / 完成事务期间), 以及由 agent 工具与批量取消的兜底路径写入时, 都不经该钩子, 载荷为空. 新增结果模型须同时补 `tests/handlers/test_protocol.py` 的用例与 `api/models/tasks.py` 的联合 (漏了联合, 该类型的详情会静默置空).

### 进度上报

Worker 在 `handle()` 前注入 `report_progress` 回调, 经 EventBus 发 `task.progress` (`{task_id, current, total, message}`); 前端写 `web/src/stores/progress.ts`. **契约**: `total > 0` 时前端按 `current/total` 显示百分比, 未上报则回退 indeterminate, Handler 不调用时静默忽略.

### 站点结果上报

SCRAPE 与 ACTOR_SCRAPE 的每个站点结果经 `invoke_source` 写入任务摘要 (契约见 [observability.md](observability.md)「站点结果单一导出」). HTTP / 拦截失败带 `SourceError` 上的 `FailureReason` 与 HTTP 状态; 未命中是 `None` → `no_usable_metadata`; 意外异常记 `unexpected` 后继续其它源.

## 共享单元

handler 之间复用的阶段逻辑, 不是一条可跳步的总管线:

| 单元 | 位置 | 复用方 | 职责 |
| ------ | ------ | -------- | ------ |
| `LibraryScan` | `library/scan.py` | REFRESH / watcher / ORGANIZE / SCAN_INVALID | 单路径分类 (跳过 / 无效 / 媒体), `unwanted_kind` 给出无效原因; 规则常量与校验在 `library/rules.py` |
| `scan_library` | `handlers/_common.py` | clouddrive 巡检 | 库目录遍历; `@in_thread` 包装 glob / stat. 入库扫描与清理清单改走 `library/cleanup/inventory.py::scan_inventory` 的显式递归 (能收集读错误并产出目录条目) |
| `LibraryTaskLocks` | `handlers/_common.py` | ORGANIZE / DELETE | `build_handlers` 构造一份注入两端, 同库执行期串行; 测试里未注入时各 handler 自建, 互不共享 |
| `finalize_media_file` | `handlers/_common.py` | SCRAPE (缓存 / 主路径) | 标记 SCRAPED + 关联 Metadata |
| `apply_file_operations` | `handlers/file.py` | ORGANIZE | 读取 MediaFile→读取 Library (可传去向库)→渲染路径→执行 file ops; 库路径 I/O 经 `@in_thread` |

库路径 (含 FUSE / NAS) 与用户浏览路径上的磁盘调用不允许在事件循环上执行: 整段同步 I/O 用 `@in_thread`, 调用方 `await fn(...)`; 已在工作线程内 (例如 `place_subtitles` 里再 `execute_organize`) 用 `.sync`, 不允许再次进入线程池. Watchdog 的 `stat` 在 observer 线程, 不经过事件循环.

`_common.py` 只放置无 `execute_file_operations` 依赖的轻量单元 (纯函数, 依赖全参数注入); `apply_file_operations` 因封装 `execute_file_operations` 而与之相邻置于 `file.py`, 避免循环导入. 前置条件不满足时返回 `None` 表示跳过. 图片下载统一经 `ResourceStore` (强制注入).

## 落盘执行

`execute_file_operations` 是落盘执行单元, 仅 ORGANIZE 经 `apply_file_operations` 调用. 不变量:

- **整理 = 复制到库路径**: 优先用 Resource 已有文件, 缺失才现场 `acquire`; 复制哪些类型由 `Library.copy_resources` (或 payload 覆盖) 决定 (见 [data-model.md](data-model.md)). `scraping.keep_existing_images` 开启时目标路径上已有的图片、预告片与非空剧照目录原样保留, 水印只打在本次写出的图上; 关闭时按本次内容覆盖, 被覆盖的旧文件先挪进回收目录 (一次 ORGANIZE 任务一个批次; 最终产物含裁切与水印, 先在库外临时目录生成再与库内文件逐字节比较, 相同则不写入也不回收; 挪动失败即报错且不覆盖原图, 写入失败则放回旧文件; 海报裁切失败只记错误日志并保留旧海报; 位置与清单见 [data-model.md](data-model.md)). 还原接口 (`api/routes/cleanup.py` 的 `image-trash`) 与 ORGANIZE / DELETE 共用 `LibraryTaskLocks`, 持锁时返回 409, 不排队等待. 写出时按新文件处理 (先删旧产物再新建, 权限与 ACL 取自库目录而非 Resource; 不走临时文件加改名, 网盘挂载不支持对刚写入的对象改名), NFO 总是重写, 覆盖前的备份与还原见 `media/nfo_backup.py`; fanart 没有刮削来源, 内容取 thumb, 随 thumb 一同写出. **旧资源回退 (Q93)**: 线上没拿到可用资源 (无 URL / 下载失败 / 占位图 `resource is upstream placeholder`; 没有 WebClient 时只查 Resource 缓存, 含内部 `/api/resources`) 的类别, `_download_images_via_store` 调 `organize/legacy_assets.py::find_legacy_assets` 在源视频所在目录找旧文件 (先 `resolve_companion_paths(源库, 视频当前位置)` 渲染出的源库模板位置, 再 `{视频名}-kind` / `{番号}-kind` / 无前缀 MDCx 名, 剧照取 `extrafanart` 目录, 预告片按常见视频扩展名; 剧照跳过 `.` 开头的文件并用 `detect_media_type` 确认是图片), 经 `LibraryImagePlacer` (即 fsops) **复制**到新位置, 旧文件保留, 旧剧照保留原扩展名; 旧资源读不了或已损坏 (截断 png、权限等) 时 `LibraryImagePlacer.place(legacy=True)` 返回 `PlaceResult.SKIPPED`, 记 warning、不写、不计入 `legacy_resources`, 整理照常继续; 旧单张图片 (thumb / poster / fanart) 不是 JPEG 时在库外临时目录转成 JPEG (`scraping.jpeg_quality`, 模板名不变); 不打水印. **不带片名的候选** (无前缀名、模板渲染出不含片名的路径、共用 `extrafanart`) 只在其所在目录按番号归并 (`sole_title` / `title_keys`: 现有视频 (扩展名取 `watcher.media_extensions` 并上内置) 加旧刮削痕迹 -- `.nfo`、`X-poster` 等带前缀图片、字幕 (扩展名取库的 `subtitle_extensions` 并上内置; 只剥 `.chs` / `.zh` / `.forced` 等已知语言属性标记; `movie.nfo` / `folder.nfo` 等通用 NFO 名不计) -- 再并上整理任务开始时 `snapshot_titles` 记的源目录快照 (`LegacyContext`, 移动任何视频之前算好, 所以前一部片被移走不影响后一部的判断); 分段后缀去掉 `-CDn` / `-C` / `-U` / `-UC` 等分段后缀, 预告片文件不算片) 只剩这一部片时认领, 否则跳过并记 info 日志. 只补缺, 判据: 新位置已有非空 thumb 与 fanart 时不回退 thumb, 已有非空 poster 不回退 poster (旧封面也只在新位置没有海报且无旧海报时才裁海报, 裁出的不打水印), 新位置已有 thumb 而缺 fanart 时优先用旧 fanart, 没有旧 fanart 才取新位置的 thumb (`watermark.enabled` 开着时不取, thumb 带角标), 剧照线上只要下到一部分就不回退 (不混入旧剧照), 剧照目录已非空不回退, 预告片模板路径或换了扩展名后的目标路径任一已有非空文件时不回退; 与目标同一路径的候选跳过 (原地整理不自复制). 没有旧 thumb 时旧 fanart 顶替. `FileOperationsResult.legacy_resources` 只含**真正写进新位置** (`PlaceResult.WRITTEN` / 预告片原本不存在) 的类别, 整理工作记录「说明」列写一句, 日志 `online resources unavailable, copied legacy files from source directory`.
- **封面角标**: `watermark.enabled` 时 poster / thumb 副本按源文件 FileInfo 与条目类型叠 PNG; Resource 原图与 fanart 不修改.
- **海报缺失**: 有码与无码在 `scraping.crop_poster` 开启时从已落盘 thumb 裁剪兜底; 其余类型不裁. `scraping.verify_cover` 开启时与刮削期同一口径, 判定不是封套扫描图 (`src/amane/media/cover_check.py::assess_cover`) 的 thumb 不裁.
- **目标占用**: 判定分为四态: 空闲 / 已就位 / 被占用 / 无法判定. 源与目标已是同一文件 (含硬链同一 inode) 时视为就位, 只跳过视频落盘, 附属文件照常重写; 被占用时跳过该文件, 不改名、不覆盖、不移动, 视频与字幕一视同仁, 由调用方按冲突记账, 冲突条目 (源路径 + 被占用的目标路径; 字幕冲突的 `path` 记字幕源路径, 不记视频源路径) 写进任务结果供界面显示, 且 `conflicts` 恒为 `conflicted` 条数的前缀 (差额只留在任务日志里), 冲突不自动解决, 未落盘的行留在源路径, 由用户自行处理. 无法判定 (stat 失败, 或两者在两次读取之间被替换) 按失败记账并带上 stat 的错误说明, 不得计入冲突或放宽为空闲. 存在性与占用判定都经 `existing_disk_path` (跟随符号链接; 读不出状态时按不存在处理, 不抛异常): 目标位置是断链符号链接时按空闲处理, MOVE 会替换它, SYMLINK 因 EEXIST 记失败. 判定与落盘之间还有窗口, MOVE / COPY 期间目标被外部写入仍会覆盖, 这条保证是尽力而为.
- **链接**: `link_template` 非空时视频就位后在库外写 STRM 或符号链接, 指向这次整理后的路径; `MediaFile.path` 仍是真实视频. 链接写入失败时, 目标路径仍在本库内则回写 path, 任务记失败以便重试补链接.
- **索引写回**: 整理后路径仍在去向库 (默认本库) 内则更新 `MediaFile.path`, 去向库不是本库时同一写事务里一并改 `library_id` (`update_media_file_path`); 已不在去向库内且源路径不在磁盘上则删除该行. 只有整理到去向库才改 `library_id`. 目标路径已被另一行占用时删除本行, 占用行缺少刮削字段则补上.
- **整理去向**: 库设了 `organize_target_id` / `misfit_target_id` 时, 已刮削文件按「查重 → 放错库判定 → 系列文件夹校验 (只对不放错的片) → 落盘」处理: 放错的去纠错库, 其余去整理库. 落盘形态 (模板、链接、库根、`write_nfo`、`copy_resources`) 取去向库, 取得与识别 (`move_mode`、字幕扩展名、预告片与黑名单规则、最小文件大小、系列判定) 取本库, 手动与自动整理口径一致; 腾空目录按本库根剪枝. 开始时按库 id 升序取本库与两个去向库的 `LibraryTaskLocks`; 去向库目录不存在则任务失败. 去向库是模板引用 `{series}` 的单集库 (保存校验之前遗留的数据) 时, 无系列的片记失败且不落盘. 删库把指向它的列置空, 此时放错库判定因缺纠错库而不执行.
- **整理工作文件**: 只在本库设了任一去向时写, 位置是整理库根 (未设则本库根): 记录 CSV 逐文件追加, 进度 TXT 在任务结束 (含失败) 时整份重写. 它们是日志: 不经 `fsops` (测试模式撤回不删), 写出过 safe_dirs 检查, 失败只记警告; 文件名登记在 `library/rules.py`, 扫描、监控与清理清单忽略它们. 格式见 `organize/worklog.py`.
- **失效索引**: 落盘前只对本次读到的行探活 (path 不存在或不在本库内则删除), 范围外的行不读取、不探活. 占用判定只看磁盘, 索引里有另一行指向同一路径不构成冲突.
- **腾空目录**: payload 的 `prune_empty_dirs` (默认开) 为真且整理方式为移动时, 落盘后删除本次移动腾空的祖先目录. 自底向上, 只把 `ENOTEMPTY` 当作非空, 库根与保留目录 (`.amane_trash` / `.amane_undo`) 不删; 复制 / 硬链接 / 符号链接不移走源文件, 不产生腾空目录. 删除与剪枝共用 `library/delete.py` 的执行单元 (字面路径边界, 不跟随符号链接, 不跨越挂载点).

## 清理清单

清单有两个产出方: `SCAN_INVALID` 的全库只读遍历, 与 `REFRESH` 整库扫描的顺带产出 (同一趟遍历, 媒体命中用于增删), 两者产出的条目集合相同. 回收目录展开由只读接口产出回收目录来源清单, 走同一套删除. `DELETE` 按清单执行, 清单是它唯一的路径来源:

- **进程内**: 存放挂在 `AppRuntime.inventory_store`, 按库与来源分组 (规则 / 回收目录 / 选中项展开各一组, 打开回收目录因此不挤掉正在复核的选中项清单) 保留最近四份, 24 小时过期; 不落库, 重启即丢. 库路径修改或库删除时丢弃该库清单.
- **残留目录**: 整棵子树只含附属文件 (NFO / 图片 / 字幕)、祖先的直接子项里没有媒体的目录, 登记为一条 `orphan` 容器条目 (`InventoryEntry.expandable`); 判定规则见 `library/cleanup/orphan.py::OrphanScan.verdict`. 容器自身不是删除目标 (执行时跳过, 删空后由剪枝回收目录), 子树内容一律登记为普通条目, 系统产物 (操作系统与同步工具生成) 带 `noise` 标记; 子树里本来就会成为条目的空子目录与命中文件黑名单的文件同样保留. 容器在父级只算一次 (条目数与大小由子项汇总). 库根与扫描范围目录不登记为条目, 它们直接子项里的附属文件按普通条目登记, 条件只按本层算 (库内别处有正片与这一层是不是残留无关). 判定为候选但没有登记的目录只按未识别文件一种计数 (`BlockedDirs.unexplained`), 与「读不到」的 `skipped_*` 分开.
- **触顶只丢条目**: 条目上限触顶后遍历照常走完, 只是不登记条目并记下未纳入的候选数. 同一趟遍历要给 `REFRESH` 收集媒体命中, 提前收工会让 `add + remove` 把磁盘上还在的文件当成失效; 截断与未纳入数在状态接口上可见.
- **执行集合 ⊆ 清单**: `DELETE` 携带清单标识与排除项 / 纳入项; 标识不存在、已执行、库不一致或库根已变更即失败, 不重新扫描、不重新生成清单. 两者都按路径分量匹配, 相对路径按清单库根解释, 不匹配任何条目的忽略; 互为祖先时按最深的一条判定 (同深时纳入优先) — 面板用「排除一个目录 + 纳入其中一项」表达「保留这个目录, 但删掉里面的某一项」, 用户刚点的那条总是更深, 只按「纳入优先」判会让再深一层的取消勾选失效. 清单在取到同库锁之后、动第一个目标之前即置为已执行: 半执行的快照留在面板上只会显示一批磁盘上已经没有的条目, 重跑它既不会恢复已删的也不会补上没删的; 预检失败 (标识不存在 / 库不一致 / 库根变更 / 抢不到锁) 不置位, 一次都没动盘时重试仍然合理. 已执行的清单在面板侧等同于不存在, 而按标识查找仍返回它, 供执行侧区分「不存在」与「已执行过」.
- **会变的事实在执行前复验**: 残留条目与空目录条目描述的事实 (目录里没有正片 / 目录是空的) 都会在清单的 24 小时有效期里失效, 因此执行前就地重算: 谓词复用 `library/cleanup/orphan.py`, 遍历另写在 `handlers/delete.py::_reverify_subtree`, 两处的判定顺序必须一致; 冷却期不参与复验. 残留条目按宿主容器的整棵子树加每一级祖先, 容器下的条目共用一次子树复验; 空目录条目只确认目录仍为空 (执行侧删目录是递归的). 不通过的条目不进删除集合, 按失败记账并单独计数 (`DeleteResult.reverify_rejected`); 目标已经不在磁盘上不算复验拒绝, 交给执行侧按「已不存在」记账. 只复验磁盘事实: 大小判定与库设置的变化不在其中, 设置改了应当重扫. 这是 `DELETE` 唯一会重算规则的路径, 其余条目只复验存在性与边界.
- **展开提示**: 选中项展开把未能纳入的项作为码与参数 (`kind` / `path` / `count` / `detail`) 返回, 文案由面板按界面语言给出; 截断与未纳入数只走响应的 `truncated` / `dropped`.
- **边界**: 目标须在清单记录的库根内, 没有例外 — 库外的一切 (链接模式下写在链接树的 strm 与产物) 既不进清单也不删除; 库根自身与保留目录自身 (`.amane_trash` / `.amane_undo`, 含递归途中的该子树) 拒绝. 库内同时存在指向库外的符号链接时, 边界判定用字面路径, 不解析符号链接. 目录链接 (Windows 的 junction 与挂载点) 是唯一的例外形态, 三处单独处理: 遍历与选中项展开不进入 (宿主目录因此不判定为残留, 只计入未登记候选); 执行前对非链接目标复核真实路径, 真实路径在库根外即拒绝; 扫描之后才出现在残留子树里的按复验拒绝.
- **面板读取**: 状态接口只给状态与范围, 节点一律走 `inventory/nodes` 按 `offset`/`limit` 取一页 (顶层与下钻同一接口, 回收目录用响应里的 `path` 展开, 同一打开动作的重复请求复用上一次展开) — 一份清单可能有上万条候选, 整份下发会卡住面板. 清单内容生成后不变, 树因此只构建一次 (`library/cleanup/inventory.py::inventory_tree`). 节点路径一律 `/` 分隔, 面板按它做分量匹配; 折叠系统产物时 `has_children` 按过滤后的子节点算, 否则面板会给出展开后为空的行. 遍历设置与当前库配置不一致的清单按不存在处理: 它只覆盖了库的一部分, 面板不该照整库渲染. `will_be_empty` 由扫描自底向上算出, 而不是面板按清单条目推断 (有效媒体不是条目); 面板还要确认该子树里没有被排除的条目, 否则标记预告的是一个不会发生的结果.
- **不加库列**: 清单与剪枝开关都只存在于任务 payload, 没有需要从库里取真值的读取路径.

## 刮削期资源物化

`ScrapeHandler` 在聚合后、`upsert_metadata` 前调用 `materialize_images` (`src/amane/media/pipeline.py`) — 二进制写入 Resource 目录的主路径, 与是否整理无关:

- **`scraping.download_resources`** 控制本步下载哪些类型 (thumb / poster / extrafanart / trailer).
- **候选按序尝试, 命中即停**: 候选是同一张图的回退链, 首选成功后再下载后续地址只会把它在 Resource 里存成多份. 命中的那个置首位, 其余候选 (下载失败与未尝试) 保序留在尾部, 来源恢复后下次物化可重新尝试; 全部失败时列表保持原序. 未选中下载的类型无成败信息, 保持聚合优先级原序; extrafanart 为站点分组 dict, 不重排. `raw` 快照保持站点原始数据.
- 裁剪海报 → 有码与无码按 `scraping.poster_ratio` 从 thumb 右侧裁切; 刮削主流程不再超分 (见下节「图像超分」). 失败不阻断刮削.
- 候选逐张比, 首位够高即停 (字段优先级只决定尝试顺序, 不保证首位最高); 全部偏矮才裁. 尺寸一律按原图算 (超分成品另存, 不影响盘上原图), 见 [data-model.md](data-model.md) 的 `meta`.

手动裁切复用同一派生通道 (`op=crop`, `args=box:…`), 见 [data-model.md](data-model.md).

## 图像超分

刮削主流程**不再超分** (不管 `sr.enabled`), serve 也不触发. 超分只经两个任务: `POSTER_UPSCALE` (批量补做影片海报, 手动或定时, 见下) 与通用 `UPSCALE` (扫描全部 Resource). `sr.enabled` 的含义是「是否允许批量超分任务运行」, 关闭时任务返回 `success=false` / `error="超分未启用: …"` / `result.enabled=false`; `sr.concurrency` 仍是全局并发上限.

**原图与成品分开存、互不覆盖**: `Resource` 的文件 (`resources/<xx>/<hash>.<ext>`) 永远是来源原图; 成品另存 `{data_dir}/resources-sr/<xx>/<hash>.<ext>`, 路径、尺寸、sha256、媒体类型与所用参数 (`preset` / `outscale` / `output_format` / `jpeg_quality`) 记在 `Resource.meta['sr']`, 不需要迁移. 对外提供 (`GET /resources/{hash}`、整理取图、`handlers/file.py`) 时有有效成品用成品 (`ResourceStore.served` / `preferred`: 成品文件在、大小相符、`src_sha256` 仍等于原图哈希), 否则回落原图; 库文件夹里只放一份. 重新超分永远从原图出发, 不叠加放大.

**输出管线**: 工具一律输出 PNG 无损中间图 (realesrgan 恒 `-s 4`; waifu2x 取不小于 `outscale` 的最小倍率), 再由 `sr/post.py` 用 Lanczos 缩到 输入尺寸 × `sr.outscale` (2/3/4, 默认 4), 并由 Pillow 编码 (JPEG `quality=sr.jpeg_quality` 默认 92、`optimize=True`). 不用 ncnn 的 `-s 2` 配 realesrgan-x4plus (输出图块错位), 也不让 ncnn 直出 JPEG (体积约 3 倍). `sr.tile` 传给 `-t` (0 = 自动; 分块大小不影响画质). 预设只暴露两个, 屏蔽工具 / 模型; 二进制按需下到 `{data_dir}/tools/{tool}/{平台}-{架构}/`, 无可选包的目标在下载前即报错.

### POSTER_UPSCALE (批量补做海报超分)

载荷 (`PosterUpscalePayload`, 全可选): `library_id`、`media_file_ids`、`limit`、`window_start` + `window_end` (本机时间 `HH:MM`, 可跨午夜; **必须成对给出**, 只给一个返回 422)、`deadline` (绝对时刻, 与 `window_end` 取更早)、`force`.

一次运行分三段:

1. **旧资源修复** (`_repair_legacy`): 凡带旧标记 (`meta['sr']` 有、没有 `file`; 早先就地覆盖了原图、旧成品是工具直出的 JPEG) 的资源, **不论是海报还是封面 (thumb)、剧照**, 都不需要 `force`, 一律经 amane 自己的 `WebClient` (代理按网络配置) 从 `Resource.url` 重新下载原图写回原位并清掉标记; 封面只写回、不超分. 下载沿用图片代理那条路径的出口检查 (`IMAGE_FETCH_EGRESS`, 不接受内网地址, 重定向逐跳复查) 与 32 MiB 正文上限. 写回前核对下载图: 长宽比与旧标记推得的原图一致 (±1%) 且各边不小于它 (盘上字节与记录对不上时不推期望尺寸, 不做这项校验); 写回走 `net/http.py::_replace_with_retry`. 失败的跳过 (盘上现有那份不动), 原因记入 `notes`. **只有确定性失败** (占位图、404/410、不是图片、尺寸不符) 才在 `meta['sr_restore_fail']` 记次数与时间, 7 天内不再试 (`repair_backoff`); 连接失败、超时、写回失败不退避, 下次照试. 连续 10 次下载失败 (多半是网络 / 代理问题) 熔断: 本次中止, `stop_reason="repair_aborted"`. 范围跟随载荷 (限定了 `library_id` / `media_file_ids` 就只修这些影片引用的资源), `limit` 也管这一段 (与超分共用同一份预算), 进度按 `repair i/n` 上报; 先建一次「源图 -> 派生裁切」映射再逐个处理.
2. **派生海报重建**: 以这些原图为源的自动裁切海报 (`op=crop`, `args` 为比例) 随之按原图重新裁切. 先在写回前给它们打 `meta['sr_recrop']`, 中途中断下次接着做. 重建是**就地**的 (`ResourceStore.rebuild_derived`): locator、文件路径、内部 URL 都不变, 只换内容与哈希并清掉超分标记与成品, 所以 `/api/resources/{hash}` 与 Metadata 里的引用不会 404. 派生资源自带旧标记的同样按原图重建. 手动裁切框 (坐标按放大后的图量过) 不能自动重建: 记 `meta['sr_recrop_failed']` (原因), 以后不再重试、不再重复记备注; 源图没取回的 (可能下次能取回) 只记入 `notes` (`recrop_failed`), 不打该标记. 重建后的海报若满足判定, 按下面正常流程被选中超分.
3. **判定与逐张超分**: `find_pending_posters` 全从现有数据查出: 对象是未弃置影片 `poster_urls` 里第一张已有本地缓存的海报. 「已超分」= `ResourceStore.is_upscaled`, 即 `meta['sr']` 的成品文件仍在盘上、大小相符、`src_sha256` 仍等于原图哈希; 因此超分关闭期间刮到的、超分失败的海报都没有成品, 自然被选中. 需要超分 = 按**原图**判: 最长边 < `sr.max_dim_threshold`、短边 < `sr.min_short_side` (默认 800) 且文件 ≤ `sr.max_bytes_threshold`, 三者并存须同时满足. 已超分的默认不重做; 换预设 / 倍数 / 格式 / 质量后也默认不重做, `force=true` 只重做标记参数与当前设置不同的. 每张包在 try 里, 出错记 `failed` 与 `notes` 后继续下一张.

**已整理影片的库内海报**: 超分后按整理的模板算出库内海报路径 (`resolve_companion_paths`); 该路径上已有文件才更新 (没有海报或未整理的只更新资源, 整理时自然用成品). 设了**链接模板**的库跳过 (海报位置不确定, 与更新文件标记一致). 取得库锁后**重新读**影片与条目, 确认第一张本地海报仍是这个资源才放, 否则跳过记 `notes`. **只替换能确认是 amane 写出的库内海报**: 该影片文件须有 DONE 的整理记录 (`Repository.organized_media_file_ids`), 没有就跳过并记「未经 amane 整理, 库内海报不动」(不碰用户自己放的或别的工具写的图). 水印用的分辨率照更新文件标记, 经 `sync_effective_definition` 取实测宽高换算的有效值. 更新经 `LibraryImagePlacer.place(…, cover=True)`: 水印、逐字节比较、旧图进回收批次 (`TrashBatchKind.POSTER_UPSCALE`)、写盘走 fsops (受测试模式记账), `keep` 跟随 `scraping.keep_existing_images` (开着时库内已有的海报原样保留, 计入 `place_kept`; 要替换需关掉「保留已有图片」). 放图失败的海报不算做完: 在 `meta['sr_place_pending']` 记「待放图」, 下次运行只重试放图 (`PosterCandidate.place_only`), 不再重新超分; 成功 (无论是否 `place_only`) 一律清掉标记. 超分之前先重判一次是否确实还要做 (已做完的计 `skipped`), 要做才过显存守卫.

**运行窗口与显存**: 开跑时与每张之前: 给了 `window_start` 而本机时间不在 [start, end) 内就停 (`stop_reason="outside_window"`, 定时补跑、`worker.resume_on_start` 暂停后晚开跑都不会在白天跑); 到 `window_end` / `deadline` 做完当前这张就停 (`"deadline"`), `remaining` 记剩余数, 下次运行从数据重新判定天然续做. 本机时间用系统本地时区 (或注入的 zoneinfo) 按**日期**换算, 夏令时切换日的截止时刻也对. 显存守卫 (`sr/gpu_guard.py::GpuGate`, 通用 `UPSCALE` 也用): `llm.enabled` 且 `llm.base_url` 是 Ollama (去掉 `/v1` 取 origin, `GET /api/ps` 返回 `models`) 时, 开跑前与每张之前检查: 有模型留在显存里, 而没有「会用 LLM 的任务」排队 / 运行、且模型 60 秒内没被用过, 就 `POST /api/generate {"model":…, "keep_alive":0}` 卸载 (记入 `unloaded`); 否则每 60 秒再查, 等到窗口结束. 「会用 LLM 的任务」按**列出不用 LLM 的类型**判 (`_NON_LLM_TASKS`: CLEANUP / UPSCALE / POSTER_UPSCALE / SCAN_INVALID / DELETE / TEST_MODE_UNDO / DISCARD / DISCARD_RESTORE / R18_IMPORT / NFO_FIELD_SYNC / SEMANTIC_BENCHMARK), 其余类型在跑都算忙 (刮削、重刮、演员资料与推送、分类去重、译名修复、扫描时的 NFO 导入裁决、审核重试等), 新增的任务类型缺省按忙处理. 「60 秒内用过」依据 `/api/ps` 的 `expires_at`: 默认 `keep_alive` (5 分钟) 下离到期还有 4 分钟以上即刚用过; 另外两次观察之间 `expires_at` 被往后续了也算 (自定义 `keep_alive` 时靠这条). 没给窗口、或 `worker.concurrency` 为 1 (等就是空占唯一的 worker, 排在后面的翻译任务永远轮不到) 时不等, 直接停 (`stop_reason="gpu_busy"`), 留给下次. 不是 Ollama 或没启用翻译时跳过检查.

**触发与查询**: `POST /tasks` 提交 `{"type":"poster_upscale", …}` 或建定时任务 (见下「定时」). `GET /api/sr/pending?library_id=` 返回 `{enabled, pending_posters, pending_media_files, legacy_inplace, legacy_originals, legacy_crops, legacy_backoff}`: `legacy_inplace` 是带旧标记的资源**总数** (含封面、海报、裁切; `legacy_originals` 有来源地址的, `legacy_crops` 裁切派生的, `legacy_backoff` 其中还在失败退避期的), `pending_posters` 里已含仍带旧标记的海报; 供整理前检查, 不改整理流程本身.

## Worker 并发

并发上限 `worker.concurrency`. 上限是经验值: curl_cffi 浏览器指纹 + 多站点并发下过高易触发反爬.

### 主循环自愈

认领循环由 `AsyncWorker._supervise` 守护: 未捕获异常 (典型是写锁等待超时) 记录 error 后退避重启, 退避上限 60s, `retire()` 打断退避且不再拉起. 崩溃只在退役与关闭路径经 `wait_stopped` 才能观察到, 运行期没有其它读取点, 不重启即等于调度器永久停止认领. 重启不重放崩溃瞬间的认领, 已提交未登记的行与其它 RUNNING 行一样等下次清扫.

### 暂停

进程内 `_paused`, 不写入 HotSettings. 暂停只停 `claim_next_task`, 循环仍在, 已认领的继续运行, 入队不受影响. `_rebuild()` 把 pause 复制到新 worker, 避免 PATCH 配置时意外恢复领队. 与退役不同: 退役不可逆且主循环退出.

### 启动时恢复询问

`worker.held_types` (热设置, 默认空, 落盘到 `config.toml`, 重启仍有效): 列在其中的任务类型不被认领. worker 每轮认领前现读 `get_hot().worker.held_types`, 非空时传给 `claim_next_task(exclude_types=)`, 在候选查询里 `type NOT IN (...)` 排除 (其余类型照常按 priority desc、created_at asc 取; 被挡的留 QUEUED, 已 RUNNING 的不受影响). 因为现读, `AppRuntime._hot_key` 排除 `worker.held_types`, 改它不触发 worker 重建. 与暂停独立: `paused` 仍是进程内状态, 不落盘. `GET /tasks/worker` 返回 `held_types`, `POST /tasks/worker/hold|release` `{types}` 经 `ConfigManager.update` 改它 (与 `PATCH /config` 一致); 前端任务页 `HeldBanner` 显示并经确认 (按类型排队数, 整理会提示动文件) 后调 release.

`worker.resume_on_start` (`ask` 默认 / `continue` / `restart`) 决定启动清扫 (`recover_interrupted_tasks`) 之后, 队列里仍排队的刮削 / 整理 / 演员刮削 / 刷新 (`app/resume.py::RESUME_TYPES`) 怎么办. `ask`: worker 以暂停状态启动, `AppRuntime.resume_pending` 置位, `GET /tasks/resume` 返回各类型数量, `POST /tasks/resume {action}` 决定; 普通的 `POST /tasks/worker/resume` 等同 `continue` 并清状态. `restart`: 只处理启动快照 (`resume_scope`, 启动清扫后排队任务的 id 集合) 内排队的刮削 / 整理 / 刷新; 同一文件多条刮削合一 (载荷取 id 最大者, 优先级取最大), 由刮削派生的整理 (TaskLink 上有 SCRAPE 父任务) 按父刮削的载荷重刮, `use_cache` 只含 `trans`; 没有父刮削的整理与按目录 / 整库的整理原样重提 (后者优先级 -1, 尽量排在重刮之后); 刷新原样重提, 其范围已覆盖的文件不再单独重刮; 演员刮削不取消. restart 重提的刮削载荷带 `reimport_reset: true` (可选字段, 默认关, 旧载荷照常加载), `restart` 本身不删任何审核行: 清行与解锁由刮削在**旧 NFO 导入成功之后、`upsert_metadata` 之前**对该片执行 (`NfoReviewsRepoMixin.clear_stale_field_reviews`, 单事务). 旧 NFO 找不到 / 解析失败 (退回普通刮削) 时什么也不动. 规则: 删 `nfo_field_reviews` 里 PENDING / LLM 的行 (MANUAL 保留); 被清行的字段若在 `locked_fields` 里且 `legacy_nfo.import_untouched` 为真 (值与来源仍是导入写下的样子: 来源仍是 `local_nfo` 且值等于 `nfo_value` 的不论判定选了什么都算, 选网上的值等于 `online_value`, 取并集的来源仍是 `local_nfo` 且值等于两边并集; 手动写入的 `manual` 来源一律不算; 比值口径同 [llm.md](llm.md)) 才解锁, 对不上保持锁定; 规则定值的行 (LLM、`confidence` 为空、`reason` 以「规则:」开头) 当初没加锁, 只删行不解锁. 身份待审 (`identity_reviews` PENDING) 不删, 暂扣保持到重刮经 `record_identity` 重新判定; `raw` 旧 NFO 快照、评分、标签、评论、译文缓存都不动. 清掉的条数记在刮削结果 `cleared_field_reviews` 与日志里, 不在 `POST /tasks/resume` 响应里; `continue` 不带标记. 「整理落盘」的依据是 DONE 的 ORGANIZE 记录 (`organized_media_file_ids`: 结果里 `organized + misfit` 计数, 单文件范围 ≥ 1, 多文件快照须 ≥ 文件数; 完成时间须晚于文件行创建时间、最近一次 DONE 的测试模式撤回, 以及该文件最近一次 DONE 的刮削; 排队中的刮削一律重提). `discard`: 取消快照内排队的上述四类任务, 其他类型不动. `POST /tasks/resume` 串行执行 (`resume_lock`); 启动时 restart 出错退回 ask.

### 取消

`AsyncWorker.cancel_task(task_id)` 通过给运行中的 asyncio task 注入 `CancelledError`; `AppRuntime.cancel_task` 依次尝试当前与退役 worker, 批量接口与助理 bridge 都经由它.

| 场景 | 安全性 |
| ------ | ------ |
| HTTP 请求中 | 安全 (curl_cffi 断连) |
| 文件 move / hardlink 中 | **不安全** (shutil 不响应 CancelledError) |
| DB 写入中 | 安全 (session 退出时回滚) |

文件操作中取消只能等操作完成后才能真正生效. 两个已知窗口: claim 的 commit 到登记之间取消不可达 (回退的状态条件写入不覆盖已终态, 任务仍可能执行); 登记后、首次调度前被取消由 done callback 补写终态.

### 配置变更与退役

配置变更不取消运行中任务. `_apply_rebuild_unlocked()` 构建新 worker 后调用旧 worker 的 `retire()`: 同步置 `is_main=False` 并唤醒轮询, 主循环退出且不再认领; 已认领任务继续运行; 新 worker 立即开始认领. 退役 worker 由后台 `drain()` 处理: 先等主循环退出 (认领结算并登记), 再等活跃任务清零, 顺序不可交换; 清零后释放其持有的 r18 句柄与浏览器池. 连续变更时多个退役 worker 可以并存.

归属边界是**认领开始时刻**: 变更时尚未结算的那次认领仍属于旧 worker, 每次退役至多带走一个旧配置任务; PATCH 返回后开始的认领属于新 worker. 过渡期总并发为新旧 worker 上限之和; 长期挂起的任务会延迟退役 worker 的资源释放.

### 任务中途取设置

处理器经 `handlers/hot_source.py::HotSource` 取热配置、翻译器与 WebClient, 不沿用构造时那份 (刮削聚合除外, 见下); 生产的来源是 `AppRuntime.hot_source` (`LiveHotSource`), 所以退役 worker 里仍在跑的任务也读到最新值. 没注入来源的处理器 (测试、精简构造) 一律用构造时的值. 来源的 WebClient 随 `_rebuild` 更新; 翻译器按其构造参数 (不含 `llm.translate_fields`) 的指纹缓存, 参数没变重建时复用同一个. 取的时机:

- **取处理器构造时那一代 (不经来源)**: 刮削的聚合 (站点路由、字段优先级与黑名单、字段语言、旧 NFO 导入与其置信门槛), 与站点工厂、旧 NFO 裁决器同一代, 来历的 aggregate / legacy_nfo 也记这一份.
- **任务开始时定**: 批量超分的 `sr.enabled` 与候选清单; 整理的扩展名白名单.
- **每步重取**: 刮削的翻译步与图片步各自在开始前取一次 (翻译取设置与翻译器, 图片取设置与 WebClient); 来历 (`record_provenance_by_stage`) 每步记它实际用的那份, 聚合与旧 NFO 记构造时那一代的.
- **每项重取**: 整理每个文件、批量超分每张海报开始前取一次, 之后该项用同一份.
- 某步 / 某项取到的设置与上一份在该步相关的段上不同, 记一条 info `settings changed during task` (任务号、步骤、变化的设置路径, 不含值; 比对用 `observability/provenance.py::changed_paths`, 先脱敏). 密钥轮换脱敏后看不出, 翻译器换新时带 `object_replaced`.

旧翻译器没有释放路径, 用着它的任务用完即止. 浏览器池换代时, 要等此前退役的所有 worker 也排空才关 (`AppRuntime._drain_and_close`), 因为它们的任务可能在步骤开始时取过当时的 WebClient.

### 关闭

`AppRuntime.stop_workers()` 顺序: 对全部 worker (当前与退役中的) `retire()` → 逐个有界等待主循环退出 (超时 `MAIN_LOOP_STOP_TIMEOUT` 后取消主循环) → 统一 `shutdown_active()` (`worker.shutdown_timeout` 是等待活跃任务自然完成的秒数, 默认 3 (桌面壳 5 秒后强杀, 取更大没有意义), 超时才 cancel, `0` 表示立即 cancel; 数据库操作不被 cancel 打断, 取消只在操作之间生效, 见 `db/shielded.py` 的 `run_uncancellable`; 被强杀时没有任何收尾, 靠 WAL 回滚未提交事务与启动对账 (`recover_interrupted_tasks`、`reconcile_organize_intents`) 恢复) → 单次 `recover_interrupted_tasks()` (`REQUEUE_ON_SHUTDOWN` 类型放回 QUEUED, 其余标失败; 这些类型被关停取消时 worker 不写终态, 保持 RUNNING 供清扫放回) → await 后台释放任务.

`REQUEUE_ON_SHUTDOWN` 含 SCRAPE / ACTOR_SCRAPE / ORGANIZE. ORGANIZE 对取消的处理见 `OrganizeHandler._place_and_commit`: 一个文件的「挪动 → 附属文件 → 提交路径」被 shield, 取消到来时等它做完 (上限 `ORGANIZE_SHUTDOWN_GRACE`); 挪动前写 `organize_intents` 意图记录, 启动时 `reconcile_organize_intents` 对账补提交; 库监控 / 库刷新不按旧路径删有意图记录的行. 重建 worker 时退役 worker 仍在跑的任务计入新 worker 的并发上限 (`external_active`), `PATCH /api/config` 只改即时生效的分区 (`REBUILD_INERT_SECTIONS`) 或提交相同值时不重建. 

整理被强杀后的对账 (Q86): 对账只补路径时, 意图记录在提交路径**之前**改为 `phase=sidecars_pending` 并保留 (不清除; 先标后提交, 提交写库期间被取消或进程被杀也不会停在 `move` 被当成已提交清掉), 去向库根的工作文件记一行「整理被打断」, 留在源目录的字幕按模板补落到视频旁 (对账隔了一阵才做时, 这期间新放进源目录的同番号字幕也会被一并带走), 再排一个整理补写 NFO / 链接 / 图片. 记录要等补排的整理成功落盘才清; 用户在启动询问里丢弃补排的整理, 记录与工作文件仍在, 下次启动对账会再排一个 (启动时先放回被中断的任务再对账; `enqueue_organize` 只对带 `media_file_ids` 且选项相同的**排队中**整理去重, 放回的原任务若是按目录 / 整库的, 补排的整理仍会另建, 两个整理可能先后处理同一部片, 后果是原子方式重复写一次 NFO). 收尾与出口: 待补的视频已不在磁盘上时, 对账清掉记录 (工作文件留一行), 行交给整理的清点 / 监控按缺失删; 整理任务自己遇到待补记录 (清点步骤、挪动后按磁盘对账) 传 `enqueue=False`, 不再另排整理 (`enqueue` 只管待补记录这一支; 补提交成功那一支总会排一个补写的整理: 那是这部片第一次补提交, 下次对账它已是待补记录, 不会循环); 开始时就待补的文件这次没整理成功 (被查重 / 身份 / 系列等门卡跳过, 或失败) 且视频没处在「已挪未提交」的状态、记录的库根可达时, 任务正常跑完前清掉标记并在工作文件写一行 (逐条处理, 一条出错只记日志; 片长重判出错暂缓的、自动整理跳过已整理过的、多段副本没凑齐暂缓的不清, 它们之后还会被整理), 不会每次启动都排一个同样跳过的整理. 补排的整理没挪成时, 被它覆盖的记录恢复为待补原样. 删除影片记录 (`delete_media_file` / `batch_delete_media_files`、弃置 `apply_metadata_discard`、删库 `delete_library`) 同事务删掉意图记录, 测试模式撤回把库记录改回原路径后也删掉; 对账前还核对库记录路径是记录的源或目标之一, 否则当过期记录清掉 (意图表无外键, 防 id 复用后套到别的片上). 降级迁移 `c5e8a7d1b3f2` 会丢掉 `sidecars_pending` 标记 (记录回到普通的挪动意图, 对账时当作已提交清除). 强杀测试见 `tests/api/test_organize_crash_restart.py` (继续 / 重新开始 / 丢弃三条分支).

整理挪动的已知限制:
- 跨卷挪动 (`fsops.staged_move`) 在「检查目标不存在」与 `replace` 之间有极小的竞态; Windows 上 `Path.replace` 会覆盖, 未额外加锁.
- 被保留的意图 (两边内容对不上、库根不可达、提交出错) 会一直留着: 监控 / 刷新 / 清理都不会删这一行, 每次启动对账都会再记一次 warning, 需要人工核对后手动处理.
- 对账判定「同一份内容」靠大小 (「移动」方式再比修改时间), 不做内容哈希; 两个大小与修改时间都一致的不同文件会被当成同一份.
- 宽限超时后被丢下的收尾任务存在模块级 `_DETACHED`, 整理 / 测试模式撤回开始前会等它们, 但进程在此期间被强杀时只能靠意图记录与启动对账补救.

清扫必须只在全部 worker 处置完成后执行一次: `recover_interrupted_tasks` 是全库操作, 逐个 worker 清扫会把其它 worker 的运行中任务标为失败, 其完成事务随后因状态不再是 RUNNING 而静默丢弃. 等待主循环退出须在清扫之前, 否则认领尚未提交的行可能晚于清扫提交而永久 RUNNING; 该行也可能因取消落在事务提交等待中而无法被清扫覆盖, 由人工取消处置. `stop_workers(closing=False)` 供测试夹具使用: 不置关闭态, 其余步骤相同.

## 即时提交与定时提交

**即时** (`POST /tasks`): 接收 `TaskSubmission` (含全部即时 type), 经 `resolve_submission` 得到 `(TaskType, Payload)` 后建 Task. REFRESH / ORGANIZE / SCAN_INVALID 只接受 `library_id`, resolve 时由 library 派生 `path` (submission 可显式覆盖) 与 `recursive` / `patterns`; ORGANIZE 还可带 `media_file_ids`, 与显式 `path` 互斥且不含扫描字段. SCRAPE 采用 number / media_id, 二者可同时提交; **`content_type` 可空**, 为空时仅 media_id 按文件路径解析, 有 number 时按番号推断. 覆盖只作用于这一次 `POST /tasks`. ACTOR_SCRAPE 采用 `actor_id`.

**定时** (`Schedule`): 仅接受 `RoutineSubmission` (`cleanup` / `upscale` / `poster_upscale` / `r18_import` / `rescrape` / `semantic_index` / `series_refresh`). 触发时由 `CronScheduler` 用对应 Payload 的 `model_validate` 入队; `PATCH` 可修改 name / cron / enabled 与 `submission` (其 `type` 必须等于该计划的 `task_type`, 否则 422); 修改任务类型须删除后重建 (见 [api.md](api.md)).

**cron 口径是持久化格式契约**: `Schedule.cron_local` 为真时 cron 字段按服务所在机器的本机时间 (含夏令时) 解释, 为假时按 UTC (迁移前的存量行). API 与智能体写入 cron 一律置真; 前端表达式不做时区换算, 仅对 `cron_local` 为假的行把 UTC 字段换算为本机墙钟用于显示与预填. 下次运行时间只经 `scheduler/cron.py::next_run_after` 计算, 路由、智能体与调度器共用 (结果恒晚于 now: 回拨重复的那一小时不重复触发, 春季跳过的时刻按跳变前偏移解析), `edit_updates` 统一「改 cron 或停用改启用时重算 `next_run`」; 停用的计划不触发, 重新启用不补跑停用期间的触发, 应用停机期间错过的一次在启动后补跑一次.

## ACTOR_SCRAPE

`ActorScrapeHandler` 按 `HotSettings.actor_scraping` 的资料来源 / 头像来源顺序获取 (见 [config.md](config.md)). **站点之间并发, 站内按查找名串行**: 只有「名字未命中」(`not_found` / `no_usable_metadata`) 才换下一个名, 其余 `SourceError` 立即中止本站并记该原因. 裁站按 `Actor.gender` 与各站 `profile().genders`: 性别为 `unknown` 时只先查同时覆盖两性的站, 其余站**暂缓**, 第一段结束后按学到的性别对暂缓站再判一次, 可用则补一段, 未取得性别则不补; 未查站不发 HTTP、不消费其 raw 缓存. 聚合是标量填空 (含 `gender`, `unknown` 当空) + 头像优先, 无影片字段 DAG. `use_cache` 与影片同型: 含 `metadata` 时按**已查**站复用 `Actor.raw` 跳过爬虫 (非法快照降级为重爬), 且只决定是否重新爬取, 不改变写回规则. 写回以本次聚合结果为准, 空位取库内值, 锁定字段保留库内值; 参与且有结果的站点整段覆盖 `Actor.raw`, 未参与站点的快照保留; 别名并入别名行.

**采信与最新艺名** (`handlers/actor_stage_name.py`): **独立作品**: 页面列出的作品里, 该演员出演、且页面那位 (本演员, 或展示名 / 别名命中页面标题艺名的其它实体) 没有出演的影片; 多人共演的作品不算证据. 站点结果的身份核对与取值见 `aggregate/actor_identity.py` (规则与常量依据写在该文件). **作品重合是主证据**: 页面作品 (番号 `film_numbers`; minnano 只给标题 `film_titles`) 与库里该演员的影片有重合即为有佐证; 零重合只在**页面给番号**、且库里落在页面日期窗口内 (发行日不早于页面最早一部) 的影片**至少 3 部**全部不重合时才判无效 (整条不用: 资料、别名、头像都不采), 否则是无证据; 页面没列全又没有最早日期时没有窗口. 只靠标题比对的站零重合一律是无证据. 没有作品列表的结果是无证据, 冲突时不能单独胜出. 比对时, 影片的**同一个来源快照的同一份出演名单** (`Metadata.raw[站点].actors`, 旧 NFO 不算) 里同时有该演员和「页面那位」的名字, 这部片才排除 (两人必是不同人); 只在合并名单、旧 NFO 或不同来源里并列的只是可能同一人. 「页面那位」的名字取页面主名、最新艺名与含汉字假名的别名 (别名至少 3 个字符, 或至少两个站都提到), 刮削与存量脚本共用 `page_entity_names`. 生日与身材按独立来源组计票 (avbase 与 wikipedia 同组算一票), 平票保留库内原值并写 `actor_field_reviews` 待审行. 无证据又冲突、且页面上**没有一个名字** (主名与全部别名) 是展示名、可信的已有别名 (只有同一个站记录过的不算, 防止上次错配并进来的别名替错配页作证) 或被别的独立来源提到 (拉丁字母名不分先后顺序) 的站点结果判疑似错人, 同样不用并记一行; 只有页面主名孤立的冲突站, 其别名要别的来源也提到才采纳. 页面主名不是展示名、展示名只出现在页面别名里的站点结果, 没有作品重合、而且有反证 (只给标题的站, 窗口内库里至少 5 部一部都对不上; 不够判无效, 但别名不再算作名字佐证) 或生日 / 超出容差的身高与别的独立来源冲突 (三围不算; 生日与另一个独立来源组完全一致算有佐证), 或页面有作品列表而库里窗口内至少 1 部影片零重合时, 整条不用 (资料、出身地、罩杯、头像、别名都不取, 原始结果仍留在 `raw`), 只靠改名而没有冲突的页面照常采用. 采用了但身份只靠别名的站点结果记一行待审 (`unverified`), 面板显示并计入待审数; 任务摘要 `identity_unchecked_sites` 含这类整条不用的站. 字段计票打平时, 页面主名就是展示名的一边优先. 站点原始结果照常整份写进 `Actor.raw`, 不因判定删改 (第一层); 判定与依据 (证据、作品重合数、原因、页面是否列全、最早日期、窗口内影片数、排除的实体、命中的番号前 20 个、被判定快照的取得时间) 另存 `actor_identity_records` (第二层, 每次刮削按当时的 raw 与影片重算). 待审行与判定通过 `GET /actors/{id}/identity` 只读提供, 演员详情页列出; 待审行的处理 (选定取值、确认疑似错人) 的操作入口后续再做. 存量核对见 `scripts/audit_actor_identity.py` (默认只读, 不联网; `--apply` 经仓库层写库: 错误别名移进 `actor_corrections` 并写明原因, 字段回退记下原值与依据, 同一次执行共用批次号; `--revert --batch <批次号>` 还原, 字段当前值已不是当时写入的值、别名名字已存在的项视为已还原, 别名已锁定的项跳过并报告; 目标库没有升级到最新版本时报错退出, 不替用户迁移; 回退后的字段需重新推送到媒体服务器才会生效, 受影响的演员建议重刮).

**链式自动触发**: `actor_scraping.auto_scrape` 开启 (默认) 时, 影片 SCRAPE 成功后在 `ScrapeHandler` 末尾按清洗解析后的 `meta.actors` 查询 Actor 实体, **`Actor.raw` 里有 sougouwiki 以外的站点快照 (已刮过) 则跳过** (艺名核对只留 sougouwiki 快照, 不算已刮过), 其余以 **`priority=-1`** 入队 (不抢占影片任务优先级); 同 `actor_id` 已有 queued / running 时复用入队互斥. 链式块内异常只记录 warning, 不阻断刮削主流程.

## CLEANUP 悬空引用回收

Metadata 是一等公民, CLEANUP **从不**因「无关联 MediaFile」删除 Metadata. 两个独立开关: `remove_missing_files` 删路径在磁盘上不存在的 MediaFile 索引行; `remove_unreferenced_resources` 删不被任何 Metadata / Actor 媒体 URL 字段引用的 Resource. 存活引用从 `poster_urls` / `thumb_urls` / `trailer_urls` / `extrafanart_urls` 与 `Actor.image_urls` 收集, 匹配规则见 [data-model.md](data-model.md) Resource 一节.

## 调度器与监控

- `CronScheduler`: 每 60s 扫描启用的 `Schedule`, 按 `RoutineType` 入队.
- `WatcherService`: 文件系统事件 + CloudDrive webhook; 契约见 [watcher.md](watcher.md).
- `FeedService`: 远程 RSS / Atom 发现, 按每源 `next_fetch_at` 到期拉取; `auto_enqueue` 时入队 by-number SCRAPE. **不是** Schedule / Routine, 契约见 [feeds.md](feeds.md).

三者分属独立循环 (秒级反应、分钟级 routine、每源间隔的远程拉取), 合并会互相拖高 latency.

**UPSCALE 例行任务**: 扫描全部 `Resource`, 超分低质图 (成品另存, 原图不动), `limit` 限单次批量.

**POSTER_UPSCALE 例行任务**: 启动与迁移时**不**自动建. 新建或修改的 `Schedule.cron` 按本机时间 (含夏令时) 解释, `window_start` / `window_end` 同为本机时间且必须成对给出 (只给一个 422). 例 (每天本机 02:00 开跑, 08:00 截止, 先建成 disabled):

```powershell
$body = @{ name = "夜间补做海报超分"; cron = "0 2 * * *"; enabled = $false
           type = "poster_upscale"; payload = @{ window_start = "02:00"; window_end = "08:00" } } | ConvertTo-Json -Depth 4
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:<端口>/api/schedules -ContentType "application/json" -Body $body
```

确认 `sr.enabled` 打开后, 在定时任务页 (或 `PATCH /schedules/{id}` `{"enabled": true}`) 启用.

**RESCRAPE (滚动补刮)**: 与 `RefreshHandler` 同构的 fan-out — 批量任务只选目标并下发既有刮削. `targets` (`metadata` / `actor`) 每个已选项各自取一批旧条目, 以 `priority=-1` 入队非 force 任务 (见 `handlers/rescrape.py`). 复用 per-site raw 快照仅补缺失站点, 聚合阶段重放当前配置, 因此同时承担「配置变更后再次运行生效」; 它与 SCRAPE 成功后的链式 ACTOR_SCRAPE 正交 (链式跳过 `Actor.raw` 已非空的演员).

Watcher 仍不自动 ORGANIZE / DELETE: 三档 `automation` 都不提交整理, 整理只来自刮削链或用户提交. 事件归属随事件携带, 见 [watcher.md](watcher.md) / [data-model.md](data-model.md).

## 自动整理

`Library.auto_organize` 与 `automation` 正交 (none / watch 下手动刮削同样触发), 默认关闭, 只影响新后继.

- **触发**: SCRAPE 成功路径按 `payload.media_file_id` 追加一条 ORGANIZE 后继, 范围是这一个文件 (单元素 `media_file_ids`), `priority=-1` 仅表示不抢占交互提交的任务.
- **次序**: 后继在父的完成事务里创建, 父此刻已是 DONE, 因此整理必然发生在该文件刮削完成之后 — 不需要批次屏障, 也不依赖优先级. 按番号刮削没有 `MediaFile` (库因而未知), 不整理.
- **失败**: 刮削业务失败 / 崩溃 / 取消都不产生整理 (重试成功后仍会链出). 完成事务失败与后继构建失败这两条路径下文件同样停在「已刮削未落盘」, 开关开着也不会自愈, 需手动整理或重新刮削.
- **读取**: 整理结果只在任务列表与任务结果里读. 整理是对文件集合的操作, 不是库的属性, 多次整理之间不构成先后关系, 因此库响应不设整理摘要.

## 片长核对与补读视频信息 {#duration}

实际片长 (`media_files.duration`, 秒) 由三处写入: 登记 (`register_media_file`)、库扫描 (`RefreshHandler._sync_media_file`, 仅在本来就要读容器头时顺带写) 与「更新文件标记」的强制重读 (`refresh_video_info`, 读不出时保留原值). 文件大小变了 (内容换了) 时扫描先把片长写成空, 读成功再覆盖. 来源是 `media/video_probe.py` 读到的 General 轨时长 (毫秒换算); **按 General 轨的容器格式判可信, 不看后缀**: MPEG-TS / MPEG-PS / BDAV 等没有容器头的格式不取, 并与视频轨自己的时长交叉核对 (差超过 5 秒且超过 5% 不取). 存量由 `VIDEO_INFO_BACKFILL` 补读, 不在库扫描里整库补读, 避免一次扫描压满 NAS 网络盘; 补读按扩展名 (`.ts` / `.m2ts` / `.mpg` / `.vob` 等, `UNTRUSTED_DURATION_SUFFIXES`) 预先跳过不可信格式、不读盘, 单独计入 `untrusted`; 并发用 `asyncio.TaskGroup`, 一个 worker 出错其余被取消.

**一份副本**: 判定口径在 `parsing/duration.py`. 同一影片的多个文件按 `copy_groups` 分成「一份副本」: 没有分集号的文件各算一份; 有分集号的按 (库, 分组目录, 去掉分集标记后的文件名小写) 合成一份 (多段). 分集号与解析器一致 (`parse_file_info(path).cd`): 先看文件名 (`-cd1` / `-part1` 为强标记; `-A` / `-B` / `-1` 这类后缀是弱标记), 再看直接父目录 `CDn` / `PARTn` (此时分组目录取祖父目录, 因为各段在不同的子目录里). 分组键含去掉分集标记后的文件名, 所以 `X-cd1` / `X-cd2` 一组, 中字副本 `X-C-cd1` / `X-C-cd2` 另成一组. 多份副本 (普通 / 无码 / 破解 / 流出 / 中字、保留两份、跨库) 不相加, 各判各的. 弱后缀也可能是整理保留两份时加的重名后缀, 所以: 孤立的一个弱后缀文件、或与无后缀文件并存的, 都当独立一份副本; 只有一组弱后缀且分集号从 1 起连续时才当多段. 组内分集号重复、或弱后缀分集号不连续的组标记 `ambiguous`, **不判** (不建待审, 现存待审记录不动, 旧 NFO 的文件时长也按未知处理). 同目录还有同一组、但还没挂上影片 (没刮削) 的分段时也先不判, 等它刮削后由刮削钩子重判; 在凑齐之前**自动整理暂缓**这份副本已刮完的分段 (见下文「多段副本凑齐前暂缓整理」). 每份副本的时长相加, 对照 `Metadata.runtime` (分钟), 容差 `max(标称 × video_info.duration_tolerance_percent / 100, video_info.duration_tolerance_minutes)` (默认 10% 与 5 分钟), 差值大于容差才判, 恰好等于算相符, 偏长偏短同样判. 标称缺失 / 为 0、没有文件、副本里任一文件时长缺失都不判 (`duration_judgeable`). 两个容差都为 0 时文案里的实际分钟数用一位小数. **不判 ≠ 相符**: 不判时不新建待审, 但**已有的待审保持现状** (不撤、不补排整理), 与 `ambiguous` 同样处理; 否则重刮丢了标称、或文件内容换了而新时长还没读出, 都会把已拦下的副本放走. 凡是「读不出」都不新建待审: 标称缺失、任一段时长缺失、分集号对不上、传输流 / 节目流不取时长. 这是有意的 (宁可漏判不误拦), 漏掉的由补读任务读到时长后、刮削后、改设置后的重判补上.

不符的写进**身份审核** (`identity_reviews`, 见 [api.md](api.md)): `kind = duration`、`verdict = DURATION`, `reason = "片长不符：标称 X 分 / 实际 Y 分"`, `file_duration` 是该副本总秒数, `differences = [{"field": "runtime", "nfo": X, "online": Y}]` (界面据此按语言拼文案), 挂在该副本编号最小的文件上. **旧 NFO 审核与片长审核分开存**: 唯一键是 `(media_file_id, kind)`, 同一个文件可以同时有两条, 各管各的 — 旧 NFO 导入「通过」只清 `kind = nfo` 的, 片长核对只动 `kind = duration` 的; `DURATION` 行不进大模型重试 (`list_pending_identity_reviews` 只取 `nfo`). `identity_gate` 两种都查, 并按副本拦: 所在副本有待确认的片长不符时, 副本里所有分段都被拦, 同影片另一份相符的副本不受影响; 确认后一起放行. `review_retry` 与 resolve 路由清掉旧 NFO 审核后照常排整理, 由整理处理器里的门卡自然拦住不符的片长, 不绕过门卡.

`Repository.sync_duration_review(metadata_id, tolerance_percent=, tolerance_minutes=)` 在**一个写事务里**读标称片长与各文件时长再判 (批量核对前先用只读素材筛一遍, 只为不给相符的影片开写事务), 对每份副本: 不符且没有记录 → 新建; 已有待确认的 → 数字变了才刷新 (同一原因不重复建); 此前被撤掉 (`RECHECKED`) 的 → 重新转待审; 人工确认 (`CONFIRMED`) 的 → 不动; 相符 → 仍待确认的记为 `RECHECKED` 撤掉; 不判 → 不动. 副本的组成变了而留下的待审也撤掉. 新建或转回待审时用 `stamp_group` 记下当前任务的请求分组 (`group_id`, 任务页按组聚合「等审核」; 不在任务里时保留原值). 被撤掉的副本的全部文件作为 `cleared_files` 返回.

**改番号重刮 / 确认快照**: 待审的判定对象是审核所挂文件**当前**挂的影片, 不是审核行里记的那部: 批量核对的待审集合取「审核行记的影片 ∪ 审核所挂文件当前挂的影片」, `sync_duration_review` 也会处理名下的、但文件已改挂别处或已无影片的残留待审 (文件改挂了别的影片就留给那部影片的核对接手). 重判时审核行的 `metadata_id` 更新为当前影片. 人工确认过的审核只在「同一部影片、标称与实际分钟数都与确认时一致」时保持确认 (与旧 NFO 审核的 `_stays_confirmed` 同一做法, 快照就是审核行里的 `differences`), 影片换了、重刮改了标称、或时长变了, 都转回待审. 批量预筛 (`confirmed_duration_snapshots`) 排除确认过且没变的影片, 不为它们开写事务.

**撤掉或确认后补排整理**: `sync_duration_review` 返回被撤掉的副本 (`cleared_files`), `check_durations` **每部影片判完就立刻**对其中已刮削 (`SCRAPED`) 且所在库开了自动整理的文件补排 `ORGANIZE` (同库合成一个任务), 不等整批跑完. 补排的是自动整理 (`skip_organized=True`): 已按当前刮削结果整理过的文件执行时跳过 (`organized_media_file_ids`), 补排走统一入口 `Repository.enqueue_organize` (见上「单入口」): 已在同选项排队 (`QUEUED`) 整理里的文件复用那条任务、不重复排; 刮削触发的核对排除刮到的那个文件 (刮削自己已为它排了整理后继). 审核页确认片长不符 (`resolve`) 同样为整份副本补排, 并回到拦下它的那一组 (`group_id=review.group_id`). 补排不在 `sync_duration_review` 的事务里: 入队失败时审核已撤、之后的核对也不会再为它补排, 这批文件停在「已刮削未整理」, 要等它们再被刮削 (派整理后继) 或手动整理; 失败记 error 日志 (带文件 id), 不中断其余影片的核对.

**多段副本凑齐前暂缓整理**: 先刮完的分段若先被整理走, 会与后刮完的分段分到两个目录, 各自被判成「片长不符」. 所以自动整理 (`skip_organized=True`) 的门卡对「所在多段副本同目录还有没挂上影片的同组分段」(`duration_segments_pending`) 的文件暂缓: 不建审核, 结果里记 `segments_pending` 冲突, 工作文件记「分段待齐」. 最后一段刮完、刮削钩子核对没挂上待审时, `release_completed_copy` 为这份副本的其余分段补排整理 (刮到的那一段由刮削后继负责). **出口**: 手动 / 批量提交的整理 (`skip_organized` 为假) 不受暂缓限制, 是剩下的分段永远刮不成 (番号认不出、站点查不到) 时的出路; 把不要的分段删掉或移走后, 手动整理或重刮剩下的分段也会放行. 暂缓不建审核、不会永久扣住: 它只看当下有没有没刮完的同组分段.

核对的触发时机 (都只读库里已存的时长与标称片长, 不碰磁盘):
- 刮削完成后 (`ScrapeHandler`, 对该影片). **不 fail-open**: 核对本身出错时记错误, 且这次不排自动整理后继 (否则片长不符的文件可能在审核记录建出来之前被整理走), 刮削仍算成功, 结果载荷里 `duration_check_failed: true` (没出错时不出现);
- 库扫描结束时对时长有变化的影片, 以及「更新文件标记」强制重读后时长有变化的影片 (这一支核对出错只记日志, 不让该项失败);
- **删掉文件行之后**: 外键开着时挂在被删文件上的片长审核随行级联删除, 同一份副本剩下的分段若不重判, 门卡就会放行. 删行的仓储方法 (`delete_media_file`、`batch_delete_media_files`、`delete_missing_media_file`) 都返回 `RemovedMediaFiles` (删了几行、删前挂的影片), 调用方一律交给 `recheck_after_removal` 重判: 文件系统监视器的删除事件、库扫描移除、整理的清理、清理任务、删除任务、媒体文件删除 API (单个与批量)、重复审核的替换 / 保留旧的、弃置. `tests/handlers/test_duration_removal_paths.py` 逐处核对 `src` 里每个删行调用所在的函数都调了重判. 例外两处: 整理提交 (`commit_organized_media_file`: 文件是被挪走、行被占用行接替, 不是少了一段, 整理途中重判会把同一份副本还没挪的分段误判成不符) 与删库 (整库的行都删了, 副本按库分组, 其余库不受影响). 整理的清理重判出错时, 这次不放行受影响影片的文件 (记 warning); 其余路径出错只记日志, 由下一次扫描 / 启动 / 改设置的重判兜底;
- 改番号重刮: 文件从旧影片改挂新影片时, 刮削钩子对新旧两部影片都核对 (旧影片那边的副本少了一段);
- `VIDEO_INFO_BACKFILL` 结束时 (范围内全部已绑定影片, 含此前已读好的: 上一轮中断而没来得及核对的在这里补上);
- **保存 `video_info` 设置时**: `PATCH /config` 之后 `AppRuntime.schedule_duration_recheck()` 比较新旧 `video_info`, 有变化就在后台对全库重判 (与评分重算同一做法: 新一轮取代未完成的上一轮; 关机时取消并等待). 选这种而不是「重判按钮」, 是因为保存即生效不会漏、重判只读库很快、没有「改了设置忘了点」的状态; 启动时也对一遍, 兜底手改 `config.toml`.

旧 NFO 导入的 `FILE_RUNTIME` 判据 (`aggregate/reconcile.py::assess_difference`) 用的「文件时长」是同一套副本合计 (`Repository.copy_duration`: 多段相加, 缺一段或带 cd 编号却还没绑定影片时为未知), 不再拿单段去比整片标称.

## 分类重名查重

`FACET_DEDUP` (`handlers/facet_dedup.py`) 的分组与合并规则:

- **键分组**: 同一分类里 `match_key` 相同的实体直接合并, 标准名取影片最多, 打平取 id 最小. 纯拉丁字母的演员名 (无汉字假名) 的组转待审, 不自动合并. 标签组里有 `VR_TAGS` 的写法时标准名必须取它 (规则候选、大模型组同样), 手动合并也要求如此.
- **规则候选** (不含演员; 标签同样适用): 键里 `A(B)` 拆开后与别的实体键相等的; 短键 (不少于 3 个字符) 是长键前缀或后缀的 (一组超过 8 个名字的不作候选, 留给大模型从整份名单里判断).
- **大模型分组**: 名单按键排序, 每批最多 300 个, 附影片数与常见番号前缀, 规则候选作为「请特别判断」一并发送; 只允许使用名单里的名字, 组内名字必须都在输入里且不少于 2 个, `canonical` 不在组内则置空, 格式不对整批作废并记日志 (`llm/facet_dedup.py`). 请求方式沿用 `nfo_import.provider`: `claude_cli` 走本机 CLI (`build_facet_grouper`; 与旧 NFO 裁决共用 `build_handlers` 里建的同一个 `ClaudeCliClient`, 并发上限 `nfo_import.cli_max_concurrency` 与限额冷却一并共用; 冷却期间返回 `None` 即整批失败), 否则走 API. 大模型已判过而没有成组的候选不再提出; 整批失败或候选跨批的, 规则候选交人工. 没有配置大模型时规则候选全部待审, 结果里用 `llm_unconfigured` / `llm_failed` 标明, 文案由前端按多语言显示.
- **自动合并范围**: 大模型分出的组只有 `facet_dedup.llm_auto_merge_kinds` 里的分类才自动合并, 默认不含系列与标签; 键分组 (含演员) 只看 `auto_merge`, 关闭时同样转待审 (`source=key`).
- **标签字形**: 开了标签翻译且目标是中文时, 标签组标准名先取已是目标字形的写法, 都不是则取 `to_target_glyphs` 后的写法 (改名并入); VR 固定写法优先. 禁止合并写下「目标字形 → 非目标字形」的别名规则; 审核页合并时服务端同样把标准名转成目标字形. 合并改了标签名时译名表跟随 (`handlers/tag_translation.py::follow_tag_translations`, 失败只记警告), 被改行的原值记进 `MergeRecord.translation_rows`, 撤销时还原.
- **标准名**: 组内影片最多; 打平取大模型给的 `canonical`, 再取 id 最小. 一组一个事务 (`merge_facet_group`): 标准名是新名字时影片最多的实体改名后并入其余.
- **判过的组**: 驳回或撤销过的名字集合不再提出; 新组里有两个以上名字同属某个集合时 (比对键组、规则候选、大模型组都一样) 不自动合并, 整组转待审.
- **待审替换**: 每次查重先整体替换该分类原有的待审行 (`source=sougouwiki` 的待审行除外, 它们由演员刮削与核对逐条追加, 只清掉名字已对不上现存展示名的、以及这次查重给出同一组名字的); 已处理的行保留. 改名与并入的事务同时作废涉及旧名的 sougouwiki 待审行. 演员查重先落第一步的待审结果, 再核对艺名.
- **演员艺名核对** (仅 `kind=actor`, `facet_dedup.actor_name_check`): 键分组之后, 对有影片、性别为女或未知、`raw` 里没有 sougouwiki 快照或快照 (`fetched_at`) 超过 30 天的演员逐个查 sougouwiki (受站点限速, 按展示名与别名顺序, 只有「没有这个名字」才换下一个), 结果含未找到都写回 `raw` 快照, 之后按 ACTOR_SCRAPE 同一规则采信与改名. 连续 5 个演员请求失败即停止, 失败的下次再核对; 结果带核对数、改名数、合并数、待审数、未找到数、失败数.
- 不做入队互斥: 重复提交按当前库重算, 结果幂等.

自动与手动合并、分类页的改名与合并 (片商、发行商、系列、演员) 在 `facet_dedup.sync_nfo` 开启时提交 `NFO_FIELD_SYNC`; 查重每合并一组就在任务内 `create_task` 提交 (中途取消或出错也不漏), 接口路径同样经 `create_task`. `NFO_FIELD_SYNC` 与整理共用 `LibraryTaskLocks`, 对绑定条目的每个文件按「更新文件标记」同一口径定位 NFO (整理模板路径, 退回视频旁; 视频不在盘上也按名字定位), 设置了链接模板的库位置不确定, 计入 `not_found`. 影片所在库设了 `organize_target_id` (源库, 尚未整理) 时不改 NFO, 也不退回视频旁, 只计入 `skipped_unorganized`, 整理时写新 NFO. 原地补丁只替换文本、不改其它字节, 无变化不写文件, 同一元素内因此重复的值只留第一个 (`media/nfo_marks.py::patch_nfo_facet_renames`). `reorganize` 只对视频模板含相关占位符的库提交 `ORGANIZE`. 撤销合并只改回名字仍是标准名的影片, 按记录倒着还原规则 (合并后规则又被改过则整体拒绝, 不改任何东西), 演员的原别名挂回被并演员; 爬取侧分类的自填新名不把标准名实体改回旧名, 旧名实体新建, 标准名实体只在没有影片引用时删除. 反向同步仅限恰好换掉一个名字的影片.

Agent 工具的改名与合并 (`facet_identity.py`) 不触发 NFO 同步.

## 弃置

`DISCARD` / `DISCARD_RESTORE` 只经 `POST /metadata/{id}/discard` 与 `/discard/restore` 入队 (不进通用提交入口), 同一条目有排队或运行中的弃置 / 撤销任务时 409. 会删真实视频, 顺序是安全不变量 (`handlers/discard.py`, 文件侧在 `library/discard.py`, rar 调用在 `library/rar.py`):

1. **预检**: 非 `.strm`、非链接、真实路径在库内、同名 rar 不存在、目标盘空间 ≥ max(1.05, 1 + 恢复记录占比 + 0.02) 倍原大小. 任一项不过则一个字节都不动.
2. **打包校验**: 打成随机名 `.{stem}.{8 位十六进制}.partial.rar`, `rar t` 退出码为 0, `rar lt` 按位置解析核对文件名与字节数, 源文件大小与修改时间前后一致; 全部通过才改成正式名 (从不覆盖). 多视频时任一失败整体不动原文件, 已打好的包一并撤掉.
3. **两步移走**: 原文件先在原目录改成 `.amane-discard-*` 暂存名 (整批全成或全放回, 同时探测文件是否被占用); 再在一个事务里写 `Metadata.discarded_at` / `discard` 并删除这些 `MediaFile` 行 (`apply_metadata_discard`); 成功后才真正删暂存文件. 数据库失败则放回原名并撤掉 rar. 暂存之后整段 `asyncio.shield`, 取消不会停在中间态.
4. **rar 位置**: 设 A 为 `archive_root` 的父目录; 视频目录在 A 之下放 `archive_root/{相对 A 的路径}/{stem}.rar`, 否则放 `archive_root/{库目录名}/{相对库根的路径}/{stem}.rar`. `archive_root` 须是已存在的绝对目录, 不在任何库之内也不包住任何库 (保存设置时与运行时都校验).
5. **密码**: 打包用 `-hp` (同时加密文件名), 读取用 `-p`, 无密码显式 `-p-`; 日志、异常与任务记录里一律替换为 `***`. 记录里每个压缩包存打包密码的指纹 `DiscardedArchive.password_id` (`rar.py::password_fingerprint`, 持久化格式; 带版本前缀的 `pbkdf2$轮数$盐$摘要`, 每条随机盐, 比对只经 `password_matches_fingerprint`, 它同时认升级前的固定密钥 HMAC 十六进制旧指纹, 旧指纹只读不写, 记录随下一次弃置写成新格式; 慢哈希在线程里算, 错误信息不带指纹; 不存明文, 未加密与更早的记录为空); 设置保存使 `discard.password` 变更时, 旧值并入隐藏字段 `discard.previous_passwords`. 撤销按指纹在「当前 + 历史」密码里找, 找不到则失败且不动压缩包与记录; 无指纹的包依次试当前、历史、空密码 (`rar t`).
6. **NFO**: 视频旁的 NFO 加「弃置」标签 (`NfoTagCategory.DISCARDED`, 写法随 `nfo.tags`, 视频已不在盘上也按名字定位); 失败只记日志. 撤销时去掉.
6b. **movie.nfo 副本** (`media/movie_nfo.py`): 弃置后番号文件夹只剩预告片, Emby 把预告片当影片、去找 `<番号>-trailer.nfo`, 读不到 `<番号>.nfo`, 简介 / 标签 / 演员 / 评分全丢, 按「弃置」标签也筛不出. 所以弃置在 NFO 加完标签之后, 若文件夹里只剩这一部片 (没有别的影片的视频, 命中库预告片规则的不算), 把最终的 `<番号>.nfo` 复制成同目录 `movie.nfo` (Emby 读到的就是完整元数据, 播放的是预告片). 副本在 XML 声明后带一条注释 `<!-- amane-movie-nfo source="…" -->`, 记下来源 NFO 名; 只有带它的 `movie.nfo` 才会被改写或删除, 别人写的 (内容与 NFO 也不同) 一律不覆盖, 在任务结果 `notes` 里报告. 之后 Amane 任何改写这份 NFO 的路径 (文件标记、弃置标签、评分、分类改名、重新刮削写 NFO) 都经 `nfo_marks._write_atomic` / `nfo.write_nfo` 的出口调 `movie_nfo.sync_after_write`, 按注释里的来源名同步副本, 没有副本时什么也不做. 写盘一律走 `fsops` (测试模式可撤回). `<番号>-trailer.nfo` 这类 Emby 自建 NFO (Emby 开着 NFO 保存器时生成, 优先级高于 `movie.nfo`) Amane 不删, 只在结果 `notes` 与日志里提示「请关掉 Emby 的 NFO 保存器并删除它」. 撤销弃置 (放回文件) 先把 Amane 写的 `movie.nfo` 挪进库回收目录 (批次类型 `discard`) 再去标签; 「只清状态」(压缩包已不在、文件没放回) 不删副本 -- 影片仍是只剩预告片的样子, Emby 还靠它读元数据 -- 去「弃置」标签时经 NFO 写出口把副本同步成不带标签的版本. 已弃置过的影片用 `POST /metadata/discard/movie-nfo/backfill` 提交 `DISCARD_MOVIE_NFO` 任务一次性补齐 (只由用户触发, 设置页「弃置」一节有按钮; 分页读弃置记录, 有进度、可取消, 持库锁的文件夹记 `skipped_busy`, 结果逐文件夹报告补了几部、跳过几部及原因).

    **防误写误删**: 「只剩这一部片」不只看视频 -- 别的影片视频 (扩展名取 `watcher.media_extensions` 并上内置格式) 在场不写, 文件夹里按 `legacy_assets.title_keys` 归并出别的番号的痕迹 (两部都弃置时各留 NFO 与预告片) 也不写, 文件夹就是库根 (平铺) 一律不写. 来源 NFO 本身叫 `movie.nfo` (大小写不论) 时不写、不当副本, 弃置 / 补齐 / 撤销都不碰它; 别人写的 `movie.nfo` (含内容相同的) 不覆盖也不收编, 补齐任务单独计数 (`foreign_folders`) 并醒目提示: Emby 会读它, 看不到 Amane 的元数据和「弃置」标签, 确认不需要后删掉或改名再补写; 影片唯一的 NFO 就是 `movie.nfo` 时补齐报 `skipped_source` (Emby 已能读到). 补齐先一次取全部弃置记录 (按创建时间升序) 再逐个处理, 并在测试模式撤回在排队或运行时拒绝提交 (409). `sync_after_write` 先只列文件名, 没有 `movie.nfo` 就直接返回. 删副本前核对: 标记来源名不是 `movie.nfo`、来源在同目录、副本内容等于 `render_mirror(来源当前内容)`, 任一不满足就保留并报告原因; 删时挪进库内回收目录 (`TrashBatch`, 测试模式下同时记账, 可还原), 不永久删.
7. **残留判定**: 弃置后番号文件夹只剩 NFO 与图片, 是有意保留的 (以后放回视频即可播放). `OrphanScan.protected_dirs` 取自全部已弃置条目记录的原视频所在目录 (`list_discarded_video_dirs`), 这些目录及其上级不判为残留 (SCAN_INVALID / REFRESH 的清单与 DELETE 的复验一致), 目录里命中黑名单等的无效文件照旧列出.
8. **撤销**: 压缩包缺失时 API 返回 409, 须带 `clear_only` 才只清状态. 解压到 rar 所在目录下的 `.amane-restore-*` 临时目录, 校验文件名与字节数后再放回; 目标已存在则整体失败不覆盖; rar 本身保留. 已弃置条目不能合并. 撤销后 rar 留在等待上传文件夹, 再次弃置会因同名 rar 已存在而被拒 (不覆盖), 错误文字指明该 rar, 请用户先移走或删除.

测试模式下暂存文件的「真删」走 `fsops.remove`, 即进存放处而不真删; 「全部还原」会放回视频但不撤弃置状态, 须用「撤销弃置」.

## 测试模式

`HotSettings.test_mode.enabled` 开启 (默认读 `AMANE_DEV`) 时, 对媒体库路径的每次写盘先记后做: `ChangeJournal` (`{data_dir}/test_mode/journal.jsonl`, 每行 `begin` 意图或 `done` 完成, fsync) 先落意图, 再动磁盘. 关闭时 `library/fsops.py` 的原语直通原操作, 不写账本.

- **保全**: 会覆盖或删除既有文件的操作先把原件挪进 `{库根}/.amane_undo/{seq}-{随机后缀}/{相对路径}` (库外目标放在其所在目录旁, 目录独占创建), 不真删; 账本记磁盘上的真实文件名 (大小写不敏感的文件系统); `fsops.raw_move` 只在跨设备时复制, 目标已存在一律失败; DELETE 在测试模式下释放空间恒为 0. `fsops.create` 写失败时把本次保全的原件放回原位. 原子写 (临时文件 + 改名, 如「更新文件标记」补丁 NFO) 在测试模式下改走「保全原件 + 创建新件」, 不在库内产生临时文件; 图片替换经 `LibraryImagePlacer` 先回收旧图再写入, 同样记账.
- **撤回**: `TEST_MODE_UNDO` 持全部库锁 (按库 id 升序, 含链接树等库外条目), 倒序逐条独立撤回, 完成后对全部被暂停的库入队 REFRESH 后继 (`scan` 为 add, 不联网刮削).
  - **暂停监控**: 文件先挪回、数据库路径随后才改回, 这段时间库监控会把挪回的文件当新文件登记并刮削整理, 原行成幽灵. 撤回期间 `library/watch_suspension.py` 的进程级单例让 `WatcherService` 忽略全部库根下的 found / deleted / moved 事件, 结束后再延迟 `max(10, 防抖×2+2)` 秒恢复 (迟到的事件此时命中已改回的行). `POST /test-mode/undo` 在有整理 / 刮削 / 重刮 / 删除 / 刷新任务排队或运行时 409, 撤回排队或运行期间刮削完成也不派自动整理, 删库同样 409. 测试用例间由 `tests/conftest.py` 的 autouse fixture 复位单例.
  - **代价与遗漏**: 全部库各排一次 REFRESH(add): 库大时是整库扫描, CloudDrive 库要整树扫描 (较慢); 它只补新增, 补不回暂停期间被丢掉的删除事件 (用户那段时间真删的文件, 索引里的行要等下一次含删除的扫描才清掉).
  - **配对**: 每条 `MEDIA_PATH` 与 seq 比它小、离它最近的同 `(path, dest)` 的 MOVE 配成一对紧挨着撤回 (A→B→A→B 往返不会错配), 没配上的排最后. 撤回期间的写盘不记账. 只删指纹一致的 amane 产物 (≤64 MB 比内容哈希, 更大的比大小与修改时间 ±5 秒, 因 SMB 会改写关闭后的写入时间); 每撤回一条追加 `undone` 标记 (fsync), 中断后重跑跳过已标记的条目; 撤回到某条 CREATE 时, 同一路径上紧挨在它之前的 PRESERVE / MOVE 的去处若已空则跳过它 (按整张账本含已标记条目配对, 执行到该条时才看磁盘, 见 `src/amane/library/undo.py::plan_undo`); 目标被占或文件被改过则跳过并计入结果, 绝不覆盖或删除用户的东西. 未 `done` 的条目按磁盘实况保守处理. 数据库行不退回, 只有 `MEDIA_PATH` 条目把仍指向新路径的行改回旧路径 (整理到别的库时连同所属库), 它在全部文件条目之后处理, 且只在文件确已回到旧位置时才改. 序号 (`seq`) 跨重启与清空都不复用.
- **确认**: `POST /test-mode/commit` 先原子清掉账本里已读到的条目、再删它们的存放目录 (删不掉的作为孤儿目录在响应里报告), 之后追加的条目不受影响; `GET /test-mode` (只给设置页卡片用, 顶栏读配置) 另扫库根与账本出现过的 `.amane_undo` 里账本没记的目录作为残留 (按存放目录名对照账本全部条目, 不看路径写法, 两个接口范围相同), `POST /test-mode/clear-residues` 在持全部库锁、无撤回 / 整理 / 删除时永久删除它们 (只列只删符合 `{seq}-{8 位十六进制}` 命名的目录, 拒绝符号链接与 junction 等重解析点, 含 `.amane_undo` 本身; 提交清空同样拒绝); `batch/restore-nfo` 同样持库锁; 撤回 / ORGANIZE / DELETE 在排队或运行时 409.
