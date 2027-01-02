# 数据库

> Alembic 标准命令直接查 [官方文档](https://alembic.sqlalchemy.org/). 本文只记 Amane 特有的决策与陷阱.
> 数据模型设计见 [data-model.md](data-model.md).

## 数据库边界

主库不是项目里唯一的数据库:

| 库 | 引擎 | 归属 | 纳入 Alembic |
|----|------|------|------------|
| `amane.db` | SQLite | 主业务库 (metadata / tasks / resources ...) | ✅ 启动期 `upgrade head` |
| `translations.db` | SQLite | LLM 译文缓存 (`user_version` 2: 键含模型名, 同模型才命中; 升级时旧行搬到 `model=''` 并留下 `translations_v1_<时间>` 备份表; 删文件即清空) | ❌ 自建表, 见 [llm.md](llm.md) |
| `embeddings.db` | SQLite | 语义向量 sidecar (删文件即清空) | ❌ 自建表, 见 [data-model.md](data-model.md) |
| `llm_rulings.db` | SQLite | 旧 NFO 冲突裁决的大模型答复留存 (只追加, 不可清) | ❌ 自建表, 见 [llm.md](llm.md) |
| `raw-pages.db` | SQLite | 影片详情页原文 (按 sha256 去重, zstd; `sources/pages.py`), `PRAGMA user_version` 自管 | ❌ 「数据」页「受保护」, 导出 / 备份 / 诊断包一律不带 |
| `.amane.lock` | 空文件 | (fork) 单实例锁 (`app/instance_lock.py`): 启动时用系统文件锁占住, 别的进程同一数据目录启动会在起 worker 与启动补做之前退出; 进程结束或崩溃时系统自动放锁, 文件留着无含义 | 不用清 |
| `sources.db` | SQLite | 第一层来源库: 站点快照观测 `snapshots` / 内容没变的 `snapshot_seen` / 页面应答 `page_fetches` / 失败尝试 `fetch_attempts` (`miss` 的尝试带搜索阶段最后 4 份页面, 其余尝试只带详情页; 搜索页正文照常存, 靠原文库按 sha 去重 (同网址同正文只存一份, 正文变了就多存一份); 尝试行永不清; (fork) 被更新结果顶掉的旧「搜不到」搜索页按 `sources.miss_page_retention_days` 清页面记录与原文) / 图片与预告逐网址的外部观测 `resource_fetches` (下载结果、被拒原因、HEAD 核对; 逻辑键 `(url, method)`, 每个网址最新的一条 GET 和一条 HEAD 各是当前行, 由 `ResourceStore` 经 `sources/resource_context.py` 写; 写入锁被占着时先进内存队列、之后每 200 条一批补写) / 保留期清理记录 `purge_log`、`purged_snapshots` (只追加, `sources/store.py`, 公共列同 lineage), `PRAGMA user_version` 自管 (v8 `page_fetches` 补列 `origin_kind` / `origin_detail` / `body_stored` (`body_stored` 1 = 这次存了正文, 0 = seen 行、只算哈希或原文库不可用, 所以 seen 行只有哈希是设计如此, 不是丢失); v7 `purge_log` 补 `retention_days`; v6 补列 `restored_at` 与 `page_fetches.size`; v5 `resource_fetches` 键改为 `(url, method)`; v4 新增 `resource_fetches`; v3: 快照逻辑键含规范化后的 `detail_url` (`net/urls.py::normalize_detail_url`, 实时与回填共用; (fork) 影片快照的键另按归属 `metadata_id` 分开, 别的片名下的行不比也不取代; 番号还没有条目时首刮写的行没归属, 建好条目后补上, 有同号片时只补这次新写下的行 (带归属的写入也不动没归属的行; 只有这一部片时照常比与取代); `metadata_id` 是第一层只追加的例外: 只填一次、原地写, 只填空值, 每行记一条 info 日志; 存量没归属的当前行启动时按番号补一次 (`sources/owner_fill.py`, 只在番号对应唯一条目时填, 提交前先把 (行 id, 影片 id) 清单写进归档 (写不成不补), 记在第二层 `lineage_repairs` 的 `snapshot_owner_v1`, 要退回时停掉程序跑 `scripts/revert_snapshot_owners.py`, 只清现值仍等于最后一条清单的行); 删片时接好指向被删快照的取代链, 记 `superseded_by = 0` 的行和回填链尾一样不被保留期清理, 撤销删片会把改过的指针改回; 引擎 `_fetch()` 也用它规范化快照里的 `source_url`, 去掉 dmm 的 `i3_ord` 等搜索名次, 同一部片内容不变时哈希才稳定); **`snapshot_seen` 行可能没有原文**: 内容没变时只记页面元信息 (`page_fetches` 的网址、状态码、大小、正文哈希), 正文不再存; 当前行及其 seen 行都没存过正文时 (回填出来的行、原文库当时不可用) 这次照样存一份. **网址入库前打码** (userinfo、查询串与 fragment 里名字像密钥的参数值换成 `***`, 其余字节原样; 原始网址只在 `page_fetches.url` 里, 已是打码后的); 旧 NFO `local_nfo` 例外: 快照里的 `source_url` 是原网址, 不规范化, 页面是 NFO 文件本身 (`origin_kind=file`); r18dev 的页面是镜像库行 (`origin_kind=db`, `origin_detail` 只含库版本与导入时间, 不含连接串); 内容没变 (只写 `snapshot_seen`) 且这份快照已有逐项相同的页面记录时 (网址、库指纹、导入时间、大小、正文哈希) 不再追加 `page_fetches` (`REPEATABLE_PAGE_ORIGINS`), 重查多少次页面记录都不涨, 「又看到一次」只记在 seen 行; 进程缓存 / 留存页命中时页面以 `origin_kind=reuse` 放回; `raw-pages.db` 不可用时快照照写, 页面只记元信息、正文哈希为空; 清理见 `sources/purge.py`, 回收包 `archive/purged-*.tar.zst`) | ❌ 「数据」页「受保护」, 只提供保留期清理; `purge_log` 记每次保留期清理 (`purge`) / 重复页面记录清理 (`dedupe`) / 还原 / 到期 |
| `compilations.db` / `sound_prints.db` | SQLite | (fork) 合集识别的 avbase 名单 / 声纹与比对结果, 见 [compilation.md](compilation.md) |
| `performer-lists.db` | SQLite | (fork) 变性/伪娘类演员名单来源的第一层原始数据: 演员条目 / 作品 (来源不再给出的标 `removed_at`) / NHpedia 页面队列 / 同步游标与运行记录 (`performer_flag/store.py`; 判定结果在主库 `movie_performer_flags` / `actor_performer_flags`, 见 [performer-flag.md](performer-flag.md)) | ❌ 自管表 (`CREATE TABLE IF NOT EXISTS`) |
| `community-cast.db` | SQLite | (fork) FC2 社区记载出演者与站内演员作品列表的第一层原始数据: 当前记录与内容变化前的历史 (`community_cast/store.py`, 见 [community-cast.md](community-cast.md)) | ❌ 自管表 (`CREATE TABLE IF NOT EXISTS`) |
| r18.dev 镜像 | **PostgreSQL** | 外部只读数据源 (用户自备实例) | ❌ schema 由 r18 dump 决定, 项目不拥有 |

r18 库由项目导入 / 管理但 schema 不受我们控制, **不能纳入 Alembic** — 项目对其只读; 兼容性靠导入期探针校验, 不靠迁移, 见 [crawlers.md](crawlers.md).

## SQLite 选型

个人媒体库单机部署: 无需多进程并发写入, 零运维 (Docker 用户不必额外起数据库容器), 文件级备份方便. 已知约束是不支持部分 ALTER TABLE、写入排他锁、JSON 字段无法高效查询 — 个人规模可接受, 超过百万行需评估迁移到 PostgreSQL. 手工备份必须用 online backup, WAL 模式下不能只 `cp amane.db`. 单条语句的绑定变量数有上限 (SQLite 3.32 起为 32766), 数量随数据增长的 id 列表必须经 `src/amane/db/repos/base.py::chunks` 分批绑定, 不得整批放进一个 `IN`.

## 索引

列表降序索引自带 rowid 升序, 可满足 `ORDER BY x DESC, id ASC`; 反向扫描仅需对并列行排序.

(fork) `ix_tasks_scrape_done_number` 只收已完成的刮削任务, 键是大写番号与完成时间; 用它的查询 (`list_site_ok_numbers`) 须把 type / status 写成字面量、番号表达式写成同样的式子.

`MediaFile.metadata_id` 的部分索引排除 `NULL`: 未关联文件不参与启动期统计, 避免片库筛选按每条元数据重复扫描媒体文件表.

(fork) 按用户输入的文字做「包含」匹配一律用 `src/amane/db/search_pattern.py::contains_pattern` 配 `escape=LIKE_ESCAPE`, `%` 与 `_` 按字面匹配; 上游新加的 `ilike(f"%{…}%")` 合并时一并换掉.

## 写入事务边界

这类写入读取前统一经 `src/amane/db/repos/base.py::acquire_write_lock` 取得写锁 (条目的 upsert / update / merge、分类治理、用户标签挂载、整理侧 `MediaFile.path` 的改路径); 事务由 Repo 公开方法提交, `src/amane/db/repos/facet_helpers.py` 内的 helper 不提交. 也可写成带源状态谓词的单条 UPDATE 并检查命中行数 (任务状态迁移, 见 `src/amane/db/repos/tasks.py`).

- Repository 与 ResourceStore 共用主库写入锁. 纯读使用 `_session()`, 写入及同一事务内的读取使用 `_write_session()`. 写会话先排队再借连接, 关闭后释放锁. 联网、资源生成和内容校验在锁外, 正式路径只在取得 SQLite 写锁后变更.
- 临界区内的查询也须收敛: 条目写入所需的分类规则按本行候选名一次读出 (候选名含别名表解析出的展示名, 见 [data-model.md](data-model.md)「分类索引」), 不读整张规则表 — 规则表规模由用户决定, 全表读会线性拉长千次写入的持锁时间.
- 写事务内不得再借连接或嵌套写会话. 需要查询或写入的通知须在会话退出后调用.
- 会话在进入该调用之前不得已有未结束的数据库事务, 否则 `BEGIN IMMEDIATE` 失败.
- 该写法依赖驱动不自行发出 `BEGIN`; 驱动或方言改为显式发出时失效.
- 番号比较一律经 `src/amane/db/models.py::metadata_number_predicate`, 才能命中 `ix_metadata_number` (`(number COLLATE NOCASE, variant)` 唯一; 只按番号查用它的前缀, 同号会返回多个兄弟条目, 取单个要带 `variant`).
- 同类窗口的另一处: `src/amane/db/repos/media.py::MediaRepoMixin.create_media_file` 直接提交, 两条并行 `REFRESH` 都会判定路径未见, 后提交者违反 `media_files.path` 的 UNIQUE 约束, 整个 `REFRESH` 失败且文件不入库. 整理改 `MediaFile.path` 时占用判定与写入须同处一个事务 (`update_media_file_path`), 先查后写会让整理整体失败; 监听侧另走 `update_media_file` 的裸 UPDATE.

连接级 PRAGMA (WAL / `synchronous=NORMAL` / `busy_timeout` / 外键) 只能在 `db/engine.py` 的连接钩子里逐连接下发, 别处另开业务引擎会退回驱动默认. 写锁被占用时连接等待至多 `busy_timeout` 才报 `database is locked`, 临界区短于该值即不失败. `synchronous=NORMAL` 的取舍限于 WAL 已开启: 掉电丢最近若干已提交事务而不损坏库, 换掉逐笔 fsync 拉长的持锁时间.

任务入队在 SQLite 写锁内判定互斥并分配 id. 创建与重试先执行 `BEGIN IMMEDIATE`, 后继复用父完成 UPDATE 的事务.

## 启动期自动迁移与安全网

`create_async_engine_from_path` (`db/engine.py`) 在创建业务引擎**之前**调用 `upgrade_sqlite_database` (`db/sqlite_migrate.py`):

1. **当前 revision 已是 head**: 什么都不做 (不备份、不升级).
2. **库中 revision 不在脚本树内** (程序被回退): 不备份、不升级, 直接报错, 保留现有备份待手工恢复.
3. **落后 head**: 先用 sqlite3 **online backup API** 写 `{db}.pre-migrate-{oldrev}-{utc}.bak` (含 WAL 一致快照; 保留规则见下文「备份保留」), 再升级.
4. **迁移连接**单独 `autocommit=False` + Alembic `transactional_ddl=True`: 整次升级 (链上全部 revision) 的 DDL 与 `alembic_version` 同一个事务 (没设 `transaction_per_migration`), 任一步失败全部回滚, 避免「表已创建但版本未升」的半成品. 业务连接不修改事务模式, 仍只开 WAL + FK.
5. **统计刷新**: 迁移完成后在业务引擎的短连接上执行 `PRAGMA analysis_limit=2000` + `ANALYZE`, 补齐 `sqlite_stat1`; 不用 `PRAGMA optimize`: 它依据 btree 路径的粗糙行数估计判断是否重新分析, 阈值边缘的结论跨平台不一致. 否则规划器对等值谓词一律估 10 行, 多个谓词并存的查询会选错索引. 该连接把 `busy_timeout` 降到 1s, 写锁被占用时放弃刷新并记 warning, 不阻断启动.

迁移内不允许文件系统 I/O 与其它无界等待: 整条链共用一个事务, 中止即整体回滚、重试仍从零开始, 而网盘挂载点上逐目录列举会把启动阻塞数分钟以上且没有可见进度. 需要遍历磁盘的回填由运行期承担 (如 `REFRESH` 库扫描). 迁移内也不允许中途 `commit()`: DDL 会随之提前落盘, 而 `alembic_version` 在 revision 返回后才推进, 失败后重跑报 `duplicate column name`.

迁移不引用会变的应用代码 (`amane.*` 的解析、比对键、清洗规则、枚举): 要用的规则抄一份固定快照进迁移, 否则以后规则改了, 旧库重放的结果跟着变. 改比对键一类落库口径时另加数据迁移. `tests/db/test_migration_stability.py` 守着这一条, 名单里是改不动的上游旧迁移.

**已知依赖现行代码的上游迁移** (13 条, 旧库升级时按升级那一刻的函数或枚举算出写入值). 只影响还没走过这些 revision 的旧库 (例如从上游版本换过来的库), 已经走过的库不变.

其中 10 条依赖的函数 fork 改过, 同一份旧库结果可能与上游不同:

| revision | 依赖 | 与上游的差别 |
|----------|------|--------------|
| `9054ebacea29` | `parse_file_info` / `infer_content_type` / `file_phase_from_path` | 「无码流出」目录下的文件 `mosaic` 写 `LEAKED` (上游为空) |
| `e06def65f72a` | `parse_file_info` 的 `definition` | 文件名带 `6K` / `5K` 的写 `6K` / `5K` (上游为空) |
| `1ed95d44b077`, `4e95bf93b0c6`, `0980003004e2` | `parse_file_info` | 当步写入值同上两行, 中文字幕标记 (`-C` / `-UC` / 「中文字幕」) 为假 (上游为真); 字幕列后来删掉, `mosaic` / `definition` 由上两条再写一遍 |
| `8dbd0fa0905e`, `ea2ffb776110`, `136fd7914700`, `6940e4cf8a80`, `dc04a8ae624e` | `parse_file_info` (`dc04` 另有 `infer_content_type`) | 只重算各自挑中的行; 路径碰上改过的规则 (如放在「无码流出」目录) 时不同 |

另 3 条依赖现行代码但目前没有差别: `05ee7dd4c06d` (枚举成员; fork 只给 `ActorGender` 加了值, 这一版之前的库里不会有), `c1334030b9f1` (`nfc_path`), `fba1fbdf3649` (`path_key`), 两个函数 fork 没改.

不改这些迁移: 改上游的迁移文件, 以后每次同步都会冲突; 现在写进库的是 fork 现行规则的值, 与运行时扫描同一口径. 以后改这些函数时记得: 旧库重放的结果跟着变.

fork 的 downgrade 要还原结构; 删了数据做不到的, 在文档字符串写明不可逆, 并在降级时报错、指向升级前备份.

CLI (`uv run alembic …`) 使用同一套 `env.py` 事务性 DDL, 但**不会**自动备份 — 依赖启动路径或手工 backup. `env.py` 自行创建的引擎在 upgrade 结束后必须 `dispose()`, 否则同一进程内多次升级 (测试) 会留下未关闭的连接.

SQLite 不能直接存储 Python `datetime`, 迁移回填中的裸 `INSERT` 须依赖 `sqlite_migrate` 在导入时注册的字符串转换, 否则会触发 Python 3.12 已弃用的默认转换.

用户更新版本后**不需要手动迁移**; 启动失败时可用 `AMANE_DATA_DIR` 指向独立目录隔离, 或用最近的 `*.pre-migrate-*.bak` 恢复 (先停服务, 换回主库文件并删除 `-wal` / `-shm`).

## 独立库升级前备份 (fork)

主库以外的库不走 Alembic, 第一次打开时自己改结构: `sources.db` / `raw-pages.db` / `outputs.db` / `translations.db` 升 `user_version`, `lineage.db` / `performer-lists.db` / `compilations.db` / `llm_rulings.db` 补列. 改之前按 `amane.db` 迁移前备份的写法在线备份到 `backups/<库名>.pre-migrate-<旧版本>-<UTC>.bak` (`store_backup.py`); 空间不够或备份失败就**不升级**, 这个库暂时用不了, 记 error 并进告警栏, 10 分钟内不重做. 只建表 / 建索引不算改结构. 新增改结构的步骤时接上 `backup_if_outdated` / `backup_if_columns_missing`.

其它库的每日备份 (`db/backup_daily.py`) **默认关**: `backup.daily_other_max_gb` 大于 0 时, 主库之外、数据目录顶层不超过这个大小的 `*.db` 也每天一份; 默认只增不删, `backup.daily_other_keep` 设成 N 才只留最近 N 份每日备份 (最新一份没通过检查或行数少了一半以上时不删; 主库与升级前备份不删). 更大的库 (页面原文库、第二层记录库长大后) 每天复制一份会很快占满盘, 只在升级前备份. 升级前备份不受这两项影响.

## 退回旧版 (fork)

程序没有把新库改回旧结构的办法. 装回旧版后:

- `amane.db`: 旧版直接起不来 (库版本高于当前代码). 换回旧的 `amane.db` (备份) 后, 已配对的浏览器要重新配对, 无人模式按关.
- `sources.db` / `raw-pages.db` / `outputs.db`: 旧版拒绝打开, **不读不写**; 期间的第一层抓取记录 / 原文 / 成果清单丢失. 这版程序起, 这种情况记 error (库名、库版本、代码版本)、进告警栏, 写这些库的任务记失败; 更早的旧版只有「写不进」的告警, 任务照样算成功.
- `translations.db`: 照常打开, 打开前先备份一份并告警.
- `lineage.db` 等只补列的库没有版本号, 旧版照常读写多出列的表.

做法: 停掉程序 → 把数据目录里要退回的库连同 `-wal` / `-shm` **一起移走** (留着新版的 `-wal` 只换主文件, 会悄悄读回新版内容或把库弄坏) → 从 `backups/` (主库的迁移前备份在数据目录顶层) 取升级前那份, 改回原库名放到数据目录 (备份若带 `-wal` 一起改名放回) → 启动旧版. 备份之后写入的数据会丢.

### alembic 降级 (只针对 `amane.db`)

- 在两个合并点 (`0388348ba1fe`、`76959a3891ff`) 上 `downgrade -1` 会报 `Ambiguous walk`, 要写明目标版本号 (或 `base`).
- 上游的迁移**不能安全降级**, 要退回用升级前备份恢复, 不改这些文件 (改了每次同步都冲突): `9054ebacea29` 退回后 `ix_metadata_number` 丢 `COLLATE NOCASE` (番号唯一不再忽略大小写), `02e6ea96c41f` 退回后 `libraries.watch_enabled` 多出 `DEFAULT 1`, `e1f4a9c7b3d2` 退回后它重建过的表里索引丢 `COLLATE NOCASE` 和 `DESC`; 改数据而 `downgrade` 是空的那些 (`reproject_*`、`drop_retired_trash_tasks`、`purge_retired_trash_tasks_by_member_name`、`nfc_media_file_paths`、`inject_censored_mapping_into_mosaic`、`merge_definition_tiers`、`normalize_metadata_scores_to_ten_point`) 数据退不回.
- fork 的 `a2d4c7e19b30`、`bc86ae35b9d2` 只改数据, 降级不还原状态与次数, 要原值用升级前备份; `7192fb1c478c` 回填的列在再退一步时整列删掉.

## 备份保留 (fork)

**自动清理暂停用**: `backup.auto_cleanup` (默认关, 界面不显示) 关着时执行器只检查备份 (`check_backups`), 不移动、不删除、不改名任何备份, 不读写封存与钉子, 手动清理与备份明细的各项操作一律拒绝, 磁盘不足的提醒在每日循环里发 (`database_backup_disk`). `backup.enabled` 只管每日备份. 唯一例外是把 `backup.daily_other_keep` 设成大于 0 (默认 0), 见「独立库升级前备份」. 下面是打开以后的行为 (用例显式打开跑).

规则与执行在 `src/amane/db/backup_retention.py` (分层、总量上限、认哪些文件见模块说明), 单份备份的检查在 `db/backup_check.py`, 刚做完那一份的处理在 `db/backup_new.py`, 接线在 `app/backup_janitor.py`. 跨模块约定:

- `backup_sqlite_database` 只负责写备份, 检查与改名交 `backup_new`; 清旧备份一律经 `backup_retention`, 按库计算, 与子目录和调用方无关, 调用处的 `keep` 不起作用.
- 只有结构损坏拦升级; 检查不了、改名不成 (留 `.part`, 满一天后清理时改回)、`quick_check` 报的个别行内容问题都照常继续并记警告.
- 执行器在 `start_app` 里先于建库登记; 没登记 (CLI、脚本、精简构造) 时做备份不删任何东西.
- 自动清理和数据页的手动清理现在都不做: `backup.auto_cleanup` 默认 `false`, 界面上不显示 (`config/manager.py`), 备份只增不删. 打开以后: 启动 10 分钟内不做 (迁移备份触发的也等), 之后在做完备份时与每天各一次; `backup.enabled` 关着、`backups/` 不可写或它本身是链接时不做, 与测试模式无关 (测试模式管媒体库里的文件).
- 最近一次清理的结果记在内存与 `backups/last-run.json`, 有提醒或没做成时进系统告警栏.
- 内容变少在 `db/backup_judge.py` 里判. 表分两档: `NOISE_TABLES` (队列、日志、缓存、计数, 逐张写理由) 清空只记录; 其余含新表都是主表. 和时间在前最近的一份比, 主表变空、少一半以上、整张没了 (迁移脚本写明删表或改名、且库版本不同的除外)、影片 / 媒体文件 / 演员 / 来源快照少 5% 以上, 记为内容变少并钉住变少前最后一份好备份; 另记每张主表的历史最大行数, 少 5% 且不少于 20 行时钉住最大那次的备份, 只钉住和提醒, 不改后面备份的判定.
- 清空属于正常的只有程序自己会删行的表; 另数标题、简介、头像等字段有值的行数 (`metadata#plot`) 一起比. 影片、媒体文件、演员按条目比 (`db/backup_entries.py`, 清单 `<备份>.ids.gz`, 坏了从备份里重读): 最后一次见到之后没有删除记录 (`db/removal_log.py`, 带时间) 或合并记录, 就保证留着的备份里还有它; 有记录的删除一次少一半以上或变空, 仍按行数钉住并写明有记录的条数.
- 人工数据每次主库备份另存 `backups/manual-*.json.gz` (`db/backup_manual.py`, 留一年, 新表要归类); 订阅地址的查询值和长串都去掉. 备份旁的小文件写不成、读不懂都不拦备份.
- 每天一次备份见 `db/backup_daily.py`: 任务在跑时顺延, 主库最多 3 天没有新备份; 和自动清理同一个开关.
- 状态在 `db/backup_state.py`: 钉子与历史最大存两份一样的 (`pins.json`、`pins-copy.json`, 带校验与序号), 里面还记着清理记录写到了哪. 三样有任何一样缺了、坏了或比上次短, 这一轮一份都不清, 告警写明是哪一份; 还有一份状态完好就照它补齐, 下一轮恢复. 只是 `verified.json` 不见了或读不出来不算记录丢了, 重查即可. 两份状态都没了, 就把当时在场的全部备份**封存** (`db/backup_seal.py`): 记在状态里并在每份旁边放 `<备份>.sealed`, 任一处说封存就算; 封存的永不移走和真删、不占名额和总量, 之后新做的照常. 钉子与封存另记大小、修改时间、指纹, 改名挪位置后转认, 认不出时这个库这一轮不清. 钉住的备份旁另放 `<备份>.pinned`, 读状态时并进来 (只会多钉), 用户确认、移走后才去掉: 把以前拷的整个数据目录或 `backups/` 覆盖回来时状态与记录彼此一致, 只有它认得出后来钉过; 写不进这一轮不清, 内容读不懂也照样钉 (页面上可确认放开); 标记一时读不了 (被占用) 时这一轮不清、不覆盖, 下一轮再读. 「不用再找」过的标记留着、改成 `released` (钉子另记在状态的 `dismissed`), 文件再出现 (原处, 或改名挪位置) 时重新钉上 / 封存. 改名、挪位置后认文件按大小、修改时间、指纹; 只有修改时间对不上、内容一样的认不准: 照样报找不到, 同时保证内容一样的备份里有一份钉住 / 封存 (「不用再找」原来那份之后它还在; 已经有一份保着就不再加, 内容没变过的库每份都一样). 算过的指纹按路径、大小、修改时间记在进程里; 钉住时没算出指纹的, 之后补. 移走 (可多份)、「不用再找」(可把封存的一起) 走 `db/backup_sealed.py`; 多份一起看独有内容时只和没选中的比; 预览给每份一个按独有内容与作证备份算出的 `basis`, 移走时带回重算, 对不上回 `changed`; 批量中途失败时代号后带已移走的份数 (`disk_full:2`); 写入失败回代号, 磁盘满是 507 `disk_full`, 且移动之前的写入失败时文件不动. `backups/` 与数据目录顶层 (备份旁文件、`backups.started`) 都没有本程序痕迹才算第一次, 所以留登记、清单之前先 `ensure_records`. 影片、媒体文件、演员的删除一律经 `db/removal_log.py` 登记, `tests/db/test_delete_sites.py` 列着全部删除语句, 新增的要归类. 确认按「库＋表」记在 `confirmed.json`; 最新一份没有检查结果时不许确认 (`busy`), 比它新的不进忽略名单.
- 确认接口带页面上显示的备份名、时间、各表前后行数, 和现状不一致或正在清理返回 409; 确认只记录, 清理仍按原来的时间做. `confirm-preview` 先给出确认后哪几份会变成可清.
- 做备份时在同一个读事务里数原库每张表, 对不上就停下并写明哪张表差多少; 行数、指纹、库版本登记在 `<备份>.json`, 之后检查先和它对; 指纹一时读不出记为没能检查, 不算损坏.
- 一个库判为完整的备份不足 3 份时一份都不删, 最新 3 份完整的总是留; 另外删除前数在用库的主要表 (`MAIN_TABLES`), 比最新备份少一半以上就整库不删. 表改名或换主要表时改对照.
- 清理不直接删: 记录先落盘, 再把备份连同旁文件改名移进 `backups/trash/<时刻>/<原相对路径>` (`db/backup_trash.py`), 满 7 天或回收文件夹超过 30 GB 才从最旧的真删, 删前再核对它有的条目在留下的备份里都有, 核对不过就留着提醒. 它不算进 `max_total_gb`; 磁盘剩余不足 20 GB 只提醒. 要用就把文件移回原位置.
- 超总量先减其它库的; 还超, 提醒满一天才减主库每天、每周那几份. (Q618) 主库不删: 最近几份、钉住的、最近 `over_keep_days` 份每日备份和这之外最近 `over_keep_weeks` 份每周备份; 只剩这些还超就只提醒, 写明至少要多少空间.
- 记录都在数据目录 `backups/`: `verified.json` (检查结果, 按大小与修改时间失效, 通过的满 7 天重查) 、`cleanup-log.jsonl` (只追加, 移走、真删、钉住、判坏、记录损坏都记)、`pins.json` 与 `pins-copy.json`、`confirmed.json`、`last-run.json`、`daily.json`.

## 撤销记录 (fork)

删除与改动之前留前像, 能放回 (`src/amane/undo/`, 表 `undo_records`, 留档 `数据目录/archive/undo/<年月>/*.json.zst`).

- 写法: 写事务里 `recording(session, ...)`, 先 `capture(表名, 编号)` (连同引用它们的子表行, 按外键与列名自动找; 此时留档已落盘), 照常改库, 最后 `commit()`. 留档写不进抛 `UndoWriteError`, 整步不做.
- 批量操作每 200 个对象一条记录、一个事务, 同一批次号, 可整批放回.
- 放回: 删掉的行写回 (原编号被占就换号, 子行的指向跟着改); 改过的列只在现值仍等于改后值时改回, 否则列出; 放回本身也记一条. 编号相同、除 `updated_at` 外整行相同、且不是这次或上次放回时写进去的行还在 (删除那一步没提交就断了) 当作已经在, 不算冲突; 回收目录里的原件已经没了、原位是另一个大小的文件时, 那个文件行不放回, 记录不算「已恢复」(同一路径的行已经在库里时照常认领, 不比大小; 自己搬回原位过的记在 `restored_note` 的 `returned` 里, 搬之前先记, 再点时不比).
- (fork, Q305) 删行时文件进了回收目录的记录 (`payload.moved`), 放回前先把文件搬回原位并清掉搬空的批次目录; 这次放回记下 `payload.retrash`, 撤销它时文件挪回回收目录原位置 (那里又登记了别的文件则不挪、行不撤), 生成的记录再带 `moved`, 可以来回. 整理意图记录不算文件行的子表, 删行与撤销都不动它.
- 某个字段的值没改回时, 它的锁和来源也不动; 别名之后又改过整组不动. 影片的演员 / 导演 / 标签名单之后又改过按项合并, 合不了时名单和关联都不放.
- 撤回新增行时, 上面又挂了东西 (外键不级联的子行、软引用、评论与用户标签) 就不删. 改名放回后, 改名之后入库、还写着新名的影片一起改回.
- 放回分批提交 (`HOLD_SECONDS`): 全程持程序内写锁, 别的进程能在批间写库; 中途出错记录停在「没恢复完」, 再点接着做. 删全部弃置片 (确认数量要一次核对) 与删媒体库不分批.
- 分类 / 演员合并 (查重页、列表里直接合并、助理工具) 走同一条路, 记 `facet_merge`: 只指向查重记录, 放回即撤销合并 (`db/repos/merge_record.py`).
- 审核动作 (NFO 判定、演员字段保留 / 采用、封面处理、分类查重驳回) 记 `review_*`, 可退回待审: 写进去的值之后又改过则整条不退 (`db/repos/review_record.py`). 采用来源后按缓存重刮并进的字段不在内.
- 启动核对只把不存在或解不开的留档标为不可恢复 (读不了的不标), 读得回来就去掉标记; 没有记录指向的留档从发现起放 7 天 (`.orphan` 标记) 再删. 留档带 zstd 校验和.
- 密钥类列不留旧值; 装用户设置的表里, JSON 与地址中的密钥同样去掉.
- 新的删除入口应当接 `recording`. 库外内容 (译文库备份) 用 `payload` 加 `HANDLERS`.
- 保留天数与总量上限见设置 `undo`; 空条目清理也走这一套.

- 分类实体、分类规则、别名、文件记录、任务记录、指定链接、信任来源、手动中文名的删除也记; 程序自己对账 / 整理清的行传 `record=False`.
- 只改不删的行 (改写影片真值与关联行、剔除规则) 用 `capture_rows`: 只取本表行, 改完按同条件重扫, 多出来的记为新增.
- 登录 Cookie 换掉时只记站名 (`record_unrestorable`), 旧值不留.
- 删弃置片数据: 缓存文件挪到记录旁 `<记录名>.files/`, 第一、二层的行与所在库记在记录里 (`undo/discard.py`), 过期时一起删.
- 上一版空条目清理的 `orphan-cleanup-*.jsonl` 启动时转成记录 (`undo/legacy.py`), 转过的改名 `.imported`.


## Batch Mode

SQLite 不支持删列、改类型等 ALTER TABLE 操作, Alembic 通过 batch mode 重建整表绕过 (创建临时表 → 拷贝数据 → 删旧表 → 重命名). 代价是大表改动会卡 (全量拷贝), 当前规模可接受; 整次升级仍包在事务性 DDL 事务里, 失败应整体回滚.

重建靠反射, 带 `COLLATE NOCASE` / `DESC` 的索引会丢: 只删一个普通列时用 `op.drop_column` (SQLite 原生 `DROP COLUMN`), 必须重建时在 batch 之后手补这些索引.

## StrEnum 列

枚举型表列用 `Field(Enum)`: SQLAlchemy 按成员名落库, ORM `select` 得到真正的枚举, FastAPI / Pydantic 对外仍是 value. Python 里成员本身就是字符串, 不能写多余的 `.value`; 注解要 `str` 时用 `str(e)`.

| 层 | 形态 |
|----|------|
| Python / API / OpenAPI / 配置 TOML | value |
| JSON 列、`Task.payload`、`translations.db` | value |
| 枚举型表列 (`Field(Enum)`) | **成员名** |

SQLite 没有原生 enum, 列仍是 VARCHAR. 不能使用 `Column(String)` 或 `values_callable` 按 value 落库 — ORM 会读出 `str`. 落库的是大写成员名 (如 `TRASH`), 不是小写值 (`trash`); 裸 SQL 的条件与写入也按成员名, ORM 比较用 `is`.

## Autogenerate 盲区

`alembic revision --autogenerate` 不能检测:

- **列重命名** — 看作「删旧列 + 加新列」而丢数据, 必须手写 batch op.
- **索引 / 约束改动** — 部分漏检, 生成完一律审一遍. SQLite 在 SQLAlchemy 2 下无法反射表达式索引, autogenerate 会 skip, 须手补 `CREATE INDEX`.
- **已知噪声**: SQLite 无原生 enum, 反射把 SA Enum 列看成 VARCHAR, autogenerate 会报 `modify_type`; 与实际 schema 无关, 忽略.
- **JSON 列内部结构** — `Metadata.raw` 等 blob 不在 autogenerate 视野里. 爬虫 / 聚合模型修改字段名或类型时**结果列与 raw 快照是两份数据**, 只修改列定义不够, 必须另写 data revision 遍历 JSON; 站点级复用会把 raw 直接交给 `MediaMetadata`, 旧 key 会被 Pydantic 静默丢弃.
- **JSON 列表列** — 非空列的空集合存 `[]` 不是 JSON `null`, 改为 NOT NULL 须先 `UPDATE … '[]'` 回填 (含字面量 `'null'`), 再 `batch_alter_table` `nullable=False`.
- **枚举列** — `Metadata.content_type` / `MediaFile.mosaic` 与 `status` 同为枚举列: 迁移里重新声明时须列全当前成员 (`sa.Enum(*Enum.__members__, name=...)`); 加成员不产生 DDL, 值口径变化才需 data revision 回填存量行. `definition` 不是枚举.

## 非空 FK 与数据回填

给**已有数据**的表加**非空** FK 列不能一步到位, 且因启动期自动 `upgrade head`, 全部步骤必须在一个 `upgrade()` 内原子完成:

1. `batch_alter_table` 加**可空**新列 (SQLite 重建表).
2. 用 `op.get_bind()` 执行裸 SQL **回填**.
3. 匹配不到的行落入一个**兜底行** (如不可删的 `Unmanaged` library), 保证迁移不中止.
4. 再 `batch_alter_table` 把回填好的列 `alter_column(nullable=False)` + `create_foreign_key` + `create_index`.

迁移测试用临时文件 DB: `command.upgrade(cfg, "<prev>")` → 插旧 schema 数据 → `upgrade("<被测 revision>")` → 断言回填结果. 升到 head 会把后续无关迁移牵进断言. ORM 模型与枚举对应 head schema, 后续迁移改列或改成员会让旧用例失效: 建行与断言都用裸 SQL 与字面量, 不得经 ORM 或引用当前枚举. 只有测启动期升级路径 (`sqlite_migrate`) 的用例才升到 head.

## 测试策略

| 场景 | 方式 | 原因 |
|------|------|------|
| 迁移逻辑测试 | 临时文件 DB + `command.upgrade` | 测试「旧→新」路径 |
| 备份 / 事务性 DDL | `tests/db/test_sqlite_migrate_safety.py` | WAL 一致备份、失败 revision 回滚、启动路径冒烟 |

业务逻辑测试与 `copy_schema` 的用法见 [testing.md](testing.md).

## 路径与配置

`alembic.ini` 只提供 `script_location`; CLI 迁移所需的库路径由 `env.py` 按 `AMANE_DATA_DIR` (默认 `./data`) 计算, 该目录不存在时先创建. 从源码检出运行时, 数据目录 (含默认的 `./data`) 若落在仓库里, `env.py`、`upgrade_sqlite_database` 与 `ConfigManager.with_cold` 都直接报错、不建任何文件 (`config/source_guard.py`); 开发时用 `AMANE_DATA_DIR` 指到仓库外. 应用启动不读 ini, 脚本目录与 URL 由 `sqlite_migrate.upgrade_sqlite_database` 直接给出.

## 迁移工作流

修改 `src/amane/db/models.py` 后, 用 `uv run alembic revision --autogenerate -m "描述"` 生成 (数据迁移用 `revision` 不加 `--autogenerate`), **绝对禁止手写 revision ID**. 生成后审脚本 — 重命名 / 特殊改动手补, 并补翻译之外的 data revision. 最后 `uv run alembic upgrade head` 本地验证 (或重启服务自动跑), 运行测试并提交迁移文件.
