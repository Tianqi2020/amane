# 离线重算 (RECOMPUTE)

规则或设置变了之后, 想知道「库里这几十万个值按新规则会变成什么」, 又不想真的重刮 (联网、调模型、改库). 离线重算用**来源库 (`sources.db`) 里已存的当前快照**, 把**刮削管线本身**在沙盒里跑一遍, 把算出的值与主库当前值比对, 结果记进第二层 `lineage.db` 的重算表, 让人先看差异再决定「采用」.

## 做法 (不另写一套聚合)

- `handlers/scrape.py::ScrapeHandler._handle` 里取 `sb = current_sandbox()` (`handlers/scrape_sandbox.py`). `sb is None` (所有普通刮削) 时行为与以前完全一样; 非空时:
  - 快照来自 `SourcesStore.current_movie_raw` (站集合以库里 `raw` 为准, 内容取来源库当前行, 再叠加 `_stale` / `_identity` / `_rescue` / `_restored_from` 标记; 来源库没有当前行的站退回库里的快照, 记进 `raw_only_sites`);
  - 所有站只用缓存: 不请求网站、不请求兜底站、不读 NAS 上的旧 NFO、不算 oshash / 文件见证里的磁盘部分;
  - 跑到「物化到 Resource」之前停下, 把算出的 `AggregatedMetadata` 等放进 `Sandbox.outcome`; 图片 / 预告 / 剧照地址要物化才定, 不逐值比较, 只看库里正在用的那张 (剧照是首组第一张) 还在不在候选里 (`lineage/image_drift.py`, 不在就算进 `changed`; 任何图片字段含只有图床根地址的网址也算差异). 物化会用上离线算不出的图 (剧照当海报、探测封面、兜底站补图), 所以联网物化写库后在第二层记下这次的候选与库值 (`image_materializations`), 两者都没变时不算差异.
- 沙盒里的仓库是 `SandboxRepo` 代理: 只读方法 (前缀 `get_` / `list_` / `has_` / `count_` / `find_` / `load_` 与 `READ_METHODS`) 照常转给真仓库, 其余方法抛 `SandboxWriteBlocked` 并记入 `blocked_writes` (出现就是程序缺陷, 该片记 `failed`).
- 合同测试 `tests/handlers/test_scrape_sandbox_contract.py` 用 AST 检查: `_handle` 里每一处写操作 (仓库写方法、登记过的写函数、把 `self._repo` 交给未登记函数) 必须在 `if sb is None` 保护下, 或在「沙盒停点」之后. 新增写操作忘了挂保护, 测试就不过.

## 模型闸门 (`llm/offline.py`)

默认**不调模型**. 重算任务用 `offline_gate(OfflineGate(allow_calls=False))` 包住管线; 每个真正发模型请求的地方 (翻译、裁决、类别判定、分类查重、本机 Claude CLI) 在发出前先 `offline.check(label)`: 闸门不放行时记下标签 (`translate:title` / `adjudicate:plot` / `genre_judge` ...) 并抛 `ModelCallSkipped`, 调用点当作「没有答复」. 留存的答复 (译文缓存、裁决留存; 译文缓存**严格只认同一模型**) 在发请求之前就被复用, 不算需要模型. `tests/llm/test_offline_gate_contract.py` 用 AST 扫 `src/amane`: 凡调用 `model_request(` 或本机 CLI `ask` / `ask_answer` 的函数, 必须先 `offline.check`. 例外: `agent/` (助理对话与会话命名) 与 `api/` 不在刮削管线里, 不扫.

`allow_model_calls=true` 时闸门放行, 其余不变 (仍然不写主库 / 第二层 / 第一层), 但模型调用本身有两处**有意保留**的写入, 方便采用时复用: ① 译文缓存 (`translator._translate_llm` 的 `self._cache.put`, 主库之外的 `trans` 缓存); ② 裁决留存 (`adjudicator._ask_kept` 的 `store.append`). 这两处不在 `blocked_side_effects` 里 (它们不是被拦下的, 是有意放行的), 登记在这里: 采用时同一模型下译文缓存与留存答复会被复用, 不再次调用模型.

**已知限制**: 模型闸门的合同测试 (`tests/llm/test_offline_gate_contract.py`) 的 AST 只认固定写法 (`model_request(`、本机 CLI 的 `ask` / `ask_answer`); 以后换了调用写法要同步改测试. 现在刮削管线里的调用点都已接了闸门.

**沙盒合同测试的盲区** (`tests/handlers/test_scrape_sandbox_contract.py`, 已知限制): ① 辅助方法只扫一层——`_handle` 里直接调用的 `self.<辅助方法>` 的方法体会扫, 辅助方法再调用的下一层不扫; ② 先把 store 赋给局部变量、再用局部变量调用的写法抓不到 (例如 `store = sources_runtime.get_store(); store.record(...)`), 新增这类写法要直接写成 `sources_runtime.get_store().xxx(...)` 或登记进 `WRITERS`.

**写库时的名字规整预演** (R4): 候选值是在 `upsert_metadata` 之前截下的, 写库时片商 / 发行商 / 系列 / 标签 / 导演还要经过治理规则、逐片结论、复合片商拆分和「按比对键归到已有实体」(`align_facets_to_existing`, 标签带字形目标). 比较前用 `Repository.preview_facet_names` 对候选做同一套只读预演 (不入会话的临时对象, 不 add / flush / 提交), 比较取预演后的值, 规则没变时不会把规整报成差异. 演员名单的写库规整 (别名、性别过滤) 不在预演里, 仍按名字比较键比对.

## 任务 `RECOMPUTE`

载荷 `RecomputePayload`: `scope` = `all` / `metadata_ids` / `rule_change_id` (登记表里还没按该规则重跑的影片, 口径同 `lineage/rule_changes.py`) / `stale_since` (最近一次判定早于某时刻的影片), `allow_model_calls` (默认 false), `max_per_second` (默认 30, 几个子进程合计), `concurrency` / `processes` (见下), `batch` (默认 200), `run_id` / `after_id` (续跑; 调模型的运行把简介是英文的片排到最后、不按 id 顺序, 续跑跳过这次运行已写进结果表的片).

- 按影片 id 升序分批; 每批结束写一次结果与进度 (`last_id`); 取消 / 中断后用 `run_id` 续跑, 沿用编号与计数, 从 `last_id` 之后接着做. 限速是各部开始时刻至少相隔 `1 / max_per_second`.
- **并行两层**: `concurrency` 是一个进程里同时算几部 (叠起数据库等待; 本进程调模型时不超过 `llm.max_concurrency`); `processes` 是分给几个子进程 (`handlers/recompute_pool.py`): 一个 Python 进程同一时刻只有一个线程在算, 计算 (聚合、规整、比对) 只用到一个核. 空 = 自动 (影片不少于 `AUTO_MIN_MOVIES` 时取逻辑核数的三分之一, 最多 `AUTO_MAX_PROCESSES`), 允许调模型时也分: 父进程建跨进程状态 (`llm/shared_slots.py`, 随 `WorkerJob.slots` 交给子进程, 挂在模型闸门上), 各模型调用点经 `offline` 的接入点合用并发名额 (`llm.max_concurrency` 与 CLI 并发)、各客户端的发起间隔与 CLI 额度冷却; 译文缓存与裁决留存由子进程直接写, CLI 单次时限缩到 `recompute.CLI_TIMEOUT_SECONDS`. 父进程只分发 (小份、谁空给谁、限速在交出前) 与按 id 顺序落表, 游标 / 计数 / 续跑 / 取消语义不变; 取消或出错时子进程直接结束, 子进程起不来退回本进程 (`RecomputeResult.processes` 记实际用了几个). 子进程的组装在 `app/recompute_worker.py`: 与 `start_app` 同一份设置与 `build_handlers`, 只读 (主库与 `lineage.db` 都 `query_only`, 后者也不建表、不回填; 不迁移、不起 worker 与定时任务), 日志经队列转回父进程写 app.log (`observability/process_logs.py`, 带 task_id 与 `worker_pid`); 入口经 bootstrap 注入 (`AppRuntime.recompute_worker`), 打包版靠 `scripts/pyinstaller_entry.py` 的 `freeze_support`. 单进程与多进程的结果应逐部相同, 用 `scripts/recompute_bench.py` 在数据副本上比对与测速 (副本里要先建空文件 `recompute-bench-copy`, 没有就拒跑).
- 单部片失败只记 `failed` (不影响其它); 比对只看「刮削会写进库」的文本 / 数值 / 名单字段, 比较是**精确**的 (名单按 `lineage/rows.py::expand` 的逐项、按顺序比), 只有写法不同 (`match_key` 相同: 全半角、大小写、简繁) 的另标 `spelling_only` (仍算差异, 不当 same, 界面单独标出); 综合评分按当前评分设置重新派生. `COMPARED_FIELDS` 由合同测试保证等于第二层登记字段 (`RECORDED`) 减去图片 / 预告地址; `needs_model` 的映射见 `lineage/recompute.py::needs_model_fields` (`adjudicate:unmask` -> 标题 / 简介 / 系列; 身份裁决与不认识的标签 -> 整部片). **锁定字段**单列为 `locked` (重算与采用都不会改它们), **需要模型才算得出的字段**单列为 `needs_model`, 都不计入 `changed`.
- (fork) 字段一样、只是第二层里有能改记成来源库原哈希的快照哈希, 也记 `differs` (明细 `stale_hashes`), 采用后改记. 没认出来源、现在认得出的海报 (`poster:unsourced`) 与链接 / 站内编号 (`link:unsourced`: 只在来源库有快照、`raw` 里没有的站给的) 同样算. 只看现行那次判定的逐站结论与现行取值行: 逐站结论只追加不标取代, 历史行算进来就永远收敛不了. 挑「要模型」的片看结果行的标签, 不看状态.
- (fork) 字段一样、只是待审的共演与库里不同 (收尾裁定改判), 也记 `differs` (明细 `costar_changes`), 采用写库时整组替换共演记录. 演员字段锁着、要模型、这次没记共演时不比; 这次没取到的来源给出的待审不算没了.
- 状态: `same` / `differs` / `needs_model` / `failed`. 打码判定按 (起点, 打码写法, 状态) 与库里的还原记录比, 这次有而库里没有的算 `differs` (值没变也要采用, 记录才改得过来); 库里大模型填的、这次待审的不算 (离线不问模型). 缺译文与打码还原裁决的片由 `scheduler/auto_model_rerun.py` 在对应模型可用时带模型补算并采用: 只算带这些标签的片 (`scope=metadata_ids`), 翻译模型暂时用不了时要译文的片整部先不算 (裁决模型没配置不挡译文), 两类各记各的重试次数; 裁决请求失败的也记 `adjudicate:unmask`.
- (fork) 重新解析出的现行快照同步进库里 `raw` 并记女优编号 (`sources/reparse_sync.py`): 拿现行的重新解析快照直接与 `raw` 比, 不看解析的代码版本. 以前漏同步的由启动后的后台步骤补一次 (不重算, 按批记进度, 做过不再扫).
- 重新解析后来源不再给的值 (`reparsed_out`): 旧值从来源库里被那次重新解析取代的快照行认 (库里 `raw` 这时已是新内容). 「有差异」结清时, 重判后换成新标记而库里还是旧格式的, 照旧算没改.
- 只写第二层 `lineage.db` 的两张表 (只追加, 同一部片只留最新结果行): `recompute_runs` (一次运行一行, 进度变化追加新行取代旧行) 与 `recompute_results` (列含 `changed_fields`、`needs_model`、`locked_fields`、`blocked_side_effects`、`raw_only_sites`、`sources_only_sites`; `detail` 是 zstd JSON, 只有 `differs` 的有, 记 `{字段: {stored, candidate}}`, 候选里还有定不下的打码处时带 `unmask_review` (候选写法, 来自 `SandboxOutcome.unmask_review`; 采用后写下的还原记录进打码还原审核)). **不写** `field_values` / `identity_judgments`, 不写主库、NFO、图片, 不排任何后续任务 (含整理); `held_types` 里的 `organize` 不受影响.
- 任务并发 1, 与会改名 / 并入分类与演员的任务 (`FACET_NAMES_SYNC`、`FACET_DEDUP`、`ACTOR_DUP_MERGE`、`REVIEW_REJUDGE`) 互斥, 与刮削不互斥. 不在 `REQUEUE_REASONS` 里 (中断后不自动重排, 用 `run_id` 续跑).

## 接口

| 接口 | 说明 |
|---|---|
| `POST /api/recompute` | 提交; 同类任务在排队 / 运行时 409 |
| `GET /api/recompute/runs` | 运行列表 (状态、进度、各状态计数) |
| `GET /api/recompute/runs/{run_id}/results?status=&field=&page=` | 该次运行的逐片结果 (**每部片只留最新一次的结果**: 之后别的运行重算过同一部片, 这里就看不到它了; 过滤与分页在 SQL 里做) |
| `GET /api/recompute/results/{metadata_id}` | 单片结果与逐字段差异 (`stored` / `candidate`) |
| `POST /api/recompute/adopt` | 对「当前结果为 differs」的片排普通刮削 `ScrapePayload(offline=True, no_organize=True)`; 其它片跳过. 身份重判冲突 (`rejudge_conflict`) 的照样采用: 那份结果是退回沿用站与站之间的旧标记算的 (旧 NFO 证人标记照样作废, `aggregate/engine.py::void_witness_marks`), 采用走同一分支. (fork) 主站标记里与冲突各站按现行 `compare_views` 已不再判为不同片的 (`aggregate/engine.py::void_rule_marks`; 没记理由的旧格式标记、兜底核对打的、用户手改与旧 NFO 证人、文件片长等依据的除外) 视为被规则改动作废, 不算冲突. 请求可带 `digests` (影片 id -> 审过的结果 `digest`): 与当前结果的候选摘要不等 (审过之后又重算过) 的拒绝并列进响应的 `stale`, 提示重新审 |

`ScrapePayload.offline`: 与沙盒同一份快照 (来源库当前行)、所有站只用缓存、不请求兜底站、模型闸门不放行, 但**正常写库、写第二层**; 这部片需要模型才算得出的字段会让这次刮削失败、什么也不写 (免得没译的原文盖掉库里的译文). 所以采用写出的值等于审过的候选值. 采用时标签收敛不登记未知类别、不落译名、解锁与翻译健康记录都放在「确定不需要模型」之后 (或跳过), 需要模型时什么都不写.

**采用本身不联网**: 离线刮削 (`offline=True`) 只写文本字段, 图片字段保持库里现值; 同一判据 (`lineage/image_drift.py`) 判出图片现值已不在候选里 (或任何图片字段含只有图床根地址的网址) 时, 写库后排一个「只重做图片」的后继 (`handlers/scrape.py::_image_redo_followups`, `parts={images}`、先用缓存、不整理), 联网只为下载图片. 采用也可能排其它后续任务 (如 `ACTOR_SCRAPE`). 离线重算本身 (只算不采用) 完全不联网.

(fork) 自动采用时, 链接与站内编号少了键的, 只有那个键 (`站` 或 `站:语言`) 被身份排除或降级才放行 (`handlers/rule_rerun.py::lost_refs`): 同站另一语言的键被排除不算.

界面是「数据」页的「离线重算」分页: 发起 (范围、每秒几部、「允许调用模型」默认关并说明)、运行列表、按状态 / 字段筛选的结果表、逐字段差异展开、多选「采用 (只刮削, 不整理)」.

## 规则登记与自动重跑

改了影片取值规则的 PR 在 `lineage/rule_changes_movie.py::MOVIE_RULES` 末尾登记一行 (解析代码改了的来源另记在 `MOVIE_RULES_REPARSE`, 见下「重新解析」) (规则文件范围见同文件 `MOVIE_RULE_PATHS`); CI (`scripts/check_rule_registration.py`) 检查漏登记 (影片 / 分类要有新编号, 改旧编号的生效时刻、给旧编号加站或只动登记表文件里别的内容都不算), 不改已有取值的在 PR 正文写一行 `rule-change(movie): none <理由>`. 分类登记在 `rule_changes_facet.py`, 演员登记是 `rule_changes.py` 里 `subject="actor"` 的条目 (规则文件范围见 `rule_changes_actor.py`); 同一个脚本一起检查, 豁免行按类别各写 (`movie` / `facet` / `actor`), 不带类别的 `rule-change: none <理由>` 三类都算. 脚本另对「站点解析改了, 但该站不能重新解析、这次也没登记补取」给出警告 (不让 CI 失败; 不影响已有值的写 `rule-change(site): none <理由>`). 会改动库里已有内容的 PR (规则登记表新增或修改了登记, 或新增迁移在升级步骤里改已有数据、删表删列; 给本次新建的表填数据、给本次新加的列填固定默认值不算) 正文另写一行 `data-change: <条数> <清单文件 SHA-256>`, 改了规则文件但没有登记的写 `data-change: none <理由>`; 同一工作流用 `scripts/check_data_change.py` 检查. 清单含片名与番号, 不进仓库也不进正文. 还没重跑过的影片登记 (`lineage/rule_reruns.py` 没有记录的) 由 `handlers/rule_rerun.py::queue_rule_rerun` 排一次全库离线重算 (`adopt_differs` + `rule_change_ids`, 不调模型), 对这次运行「有差异」的片排离线采用 (后继任务, 优先级 -1, 载荷与 `POST /api/recompute/adopt` 同一份). 会改的字段里有从有值变成空的片不自动采用, 列进任务结果 `auto_held`, 留在结果表里等人审; 标题 / 片商 / 发行日 / 片长都不变时, 规则闸门明确拒绝 (`gate_rejected`) 与重新解析后来源不再给 (`reparsed_out`, 库里值须等于库里旧快照给的) 造成的变空放行. 带重新解析的运行另扣下演员变少的片, 撤下只凭演员资料页补进的、以及两个独立完整演员表一致时单一来源补进的人除外. 链接 / 站内编号少了键的同样不自动采用; 少掉的键全部属于被身份排除或降级的站时放行 (含库里早已带排除标记、这次没重判的旧快照). 旧快照在这次才判成另一部片时, 引擎同时撤掉它的链接与编号. 库里有快照而结果里还没有它链接与编号的来源 (兜底站走缓存没取数, 或读了缓存没被采用), 只要身份判定没把它挡在外面就照记 (`aggregate/engine.py::_keep_stored_refs`). 登记表的「待重跑」与 `scope=rule_change_id` / `stale_since` 把当前结果为 `same` 的重算行也算作按规则处理过 (`lineage/rule_changes.py::_last_processed_times`).

演员登记 (`subject=actor`) 与分类登记 (`lineage/rule_changes_facet.py`) 同样自动重跑, 三类依次排: **影片 → 演员 → 分类 → NFO 过期检查**, 用到演员重算结果的影片登记 (`RuleChange.after`, 写在 `rule_changes_movie.MOVIE_RULES_AFTER`) 不进第一遍影片重算, 等演员记完 (连带重核 `recheck` 任务也都做完或失败, 不论在哪个分组) 再单独重算一遍, 然后才是分类; 由 `handlers/facet_rule_rerun.py::FacetRuleRerun` 调度. 启动时 (worker 启动前) 与每次分组通知走同一段代码, 只看库里的状态 (任务、分组、已重跑记录), 重启与改设置 (重建 worker) 都接着做:

- 只影响一部分存量的登记标 `affected_only` (影片写进 `MOVIE_RULES_AFFECTED_ONLY`, 演员直接写在条目上), 并在 `handlers/rule_targets.py` 写一个同名的挑选函数: 这一轮待跑的影片登记都带它时, 排任务时现查各函数的并集, 只算这些 (`scope=metadata_ids`); 混着一条不带的就照旧全库; 演员同理. 一部都没挑到也照排一次空的重算 (记完成与补取跟在它后面). 挑选宁可多不能漏; 说不清影响哪些的不要标. 记完之后登记表的「待重跑」算 0 (其余对象本来就不受影响).
- 影片登记在重算与它采用出来的刮削都做完之后才记已重跑; 有别的离线重算在跑就等它. 重算被打断的从那次运行记下的位置续跑 (规则与代码都没变时).
- 演员只排上次处理早于规则生效、有资料站快照的. 生效从登记的 `effective_at` 与这个库第一次见到这条登记的时刻 (表 `rule_change_first_seen`, 即换上新版的那次启动) 里较晚的算起: 登记填的时刻总早于换版本, 两者之间被旧版处理过的也要重算. 失败不超过 5 位或 5% (取大的), 或已试满 3 组, 照样记已重跑, 名单写进分组参数 `failed_actors`; 失败更多的不记, 下次启动只补失败的. 两种都不挡分类.
- 分类有任务失败的不记, 下次启动只补没做成的几条.
- 失败 / 被打断的看失败时刻: 早于程序这次启动的补排一次, 之后的等下次启动, 同一次运行里不反复重排.
- 演员任务带出来的补译简介与推送沿用同一分组, 但各步都不等它们 (`db/repos/rule_reruns.py::_TRAILING_TYPES`).
- 整串没走完时批量刮削后的查重与过期检查都先等 (`FacetRuleRerun.underway`); 分类步骤查过的几类不再另查. 过期检查整串只做一次. 程序关闭过程中不排新任务.

## 用存着的原文重新解析 (`sources/reparse.py`)

解析代码改了时, 离线重算只用快照, 新补的字段不会出现. 这一步先把第一层存着的原文 (网页; r18dev 是镜像库的原始行) 交给现行解析代码再解析一遍, **不联网、不连镜像库**: 网页客户端换成只回放的 `ReplayWebClient`, 存档里没有的网址直接报「没存」, 主机限速门见到它不排队.

- 入口按来源登记在 `_ENTRIES` (影片); 没登记的来源不动. 演员资料来源暂不支持.
- 结果与旧快照一样不写; 不一样追加新快照、旧的按取代链保留, 抓取时间沿用, 来源记 `reparse`, 网页记录照抄到新行.
- 缺页、解析出错、番号对不上、有值的字段变空: 保留旧快照并记原因. 例外: 现行解析明确不再产出的字段 (`_INTENDED_REMOVALS`); 那一页根本不是影片 (`_REJECTS`) 时新快照只剩番号, 不再供任何值.
- 每份快照做完记一行 (`lineage.db` 的 `reparse_checks`, 带代码版本), 中断后续做不重复.
- 任务参数 `RecomputePayload.reparse_sites`: 重算前对范围内影片执行; 规则登记在 `MOVIE_RULES_REPARSE` 里写了来源的, 自动重跑时带上.

## 合入前预演 (fork)

会改动已有内容的改动合入前, 用 `scripts/recompute_preview.py` 生成 `data-change` 清单. 只比「同一份快照关 / 开新规则」会漏掉处理器里的重判保险、基线上积压的差异 (规则重跑会把算出的字段差异一起采用) 与图片重做, 所以它在库副本上跑真实路径.

```
python scripts/recompute_preview.py --data-dir <在用数据目录> --work-dir <放副本的目录> --base origin/main
```

- 在要合入的分支的检出里运行. 基线代码由 `git archive` 导出到结果目录, 两边用同一个解释器 (`PYTHONPATH` 指到各自的 `src`), 依赖不同的分支不适用.
- 在用数据目录只读: 库用 sqlite backup 拷到 `<work-dir>/<时间>/data` (有重新解析的登记时才拷原页库; 系列分类另需一份只含主库的副本). 各子进程开工前把自己的副本升到所跑代码的迁移版本, 所以基线的第一份副本在挑片 (本分支升库) 之前拷; 在用库比某一侧代码新时那一侧不升、照旧跑, 输出的注意里写明. 图片缓存不拷贝: 子进程在副本里找不到文件时读在用目录的那份 (离线重算要看缓存里下到过什么图, 如高清封面取舍), 同时用审计钩子拒绝对在用数据目录的任何写 (写开、改名、删、建目录、非只读开库). 设置文件只由副本进程读取, 不拷贝、不回写 (`--config` 可换一份). 不联网、不调大模型.
- 范围: 缺省取本分支比基线新增的登记; 全带 `affected_only` 时按 `handlers/rule_targets.py` 挑片, 否则整库. `--rules` 指定登记, `--numbers <文件>` 只算清单里的番号, `--all` 整库.
- 速度: 基线与本分支同时跑, 每侧再把挑中的片均分成 `--shards N` 片 (缺省 = 逻辑核数的五分之一, 1 到 4), 共 2N 个子进程, 各约 1 GB 内存. 每个子进程一份库副本 (`data`、`movies-base-<片>`、`movies-pr-<片>`, 都在结果目录下), 共 2N 份, 每份约 4.7 GB, 开跑前确认磁盘够. 分片且有重新解析的登记时, 先在每侧第一份副本上整批解析一次, 再拷给其余各片, 结果与不分片一致. 任一子进程失败整次报错退出.
- `--compilations` (两边 `compilation/judge.py` 的规则版本不同时自动打开): 两边各重算一次合集识别 (不联网), 再按整理挑去向的次序算每个「移动」库里各文件会去哪 (只算不做, 不建库、不建目录), 差异列在 `compilations` 与 `placement`, 行数一起算进清单. 声纹库只拷比过的结果. `--compilation-settings <JSON 文件>` 让这两步按另一套合集设置算 (只在内存里).
- 输出在结果目录: `data-change.json` (`branch` / `how` / `rows`, 批准由人补) 与 `summary.txt`, 末尾打印行数与文件 SHA-256. 改过这个文件后哈希要重算.
- `rows` 只含本分支会自动采用的改动, 按 `category` 分: `only_pr`、`both_same` (积压)、`both_differ`; 只有基线会改的列在 `only_base`, 扣下的列在 `held`, 重判保险退回的列在 `rejudge_conflict`, 联网补取列在 `refetch`.
- `reason` 是按重算明细拼的, 原值错在哪要人逐条核对.
- 算不到的: 图片重做的结果 (`images`, 要联网)、补取回来的内容、演员登记、系列分类以外的分类重跑、数据库迁移改的数据; 采用那一步里比对字段之外的其它写入 (如快照同步) 不列.
- 副本含整个片库, 用完清掉 (运行末尾打印全部副本目录).

## 存量与验收

- 新增表随 `lineage.db` 打开时建立, 无存量需要迁移.
- 合入后先对约 100 部片试跑 (`scope=metadata_ids`), 核对: `blocked_side_effects` 只含预期项 (`record_sources`、`genre_canon_record`、`release_stale_locks`、`materialize_images`、`upsert_metadata`、`lineage_record`、`followups`、`note_translation_health` 等); 主库 `updated_at`、第二层 `field_values` / `identity_judgments` 行数、`sources.db` 快照行数与 `outputs.db` 行数前后不变; 爬虫与模型请求为零.
- 再全库跑 (`scope=all`), 差异清单交用户审后, 按字段挑选 `采用`.
