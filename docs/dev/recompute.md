# 离线重算 (RECOMPUTE)

规则或设置变了之后, 想知道「库里这几十万个值按新规则会变成什么」, 又不想真的重刮 (联网、调模型、改库). 离线重算用**来源库 (`sources.db`) 里已存的当前快照**, 把**刮削管线本身**在沙盒里跑一遍, 把算出的值与主库当前值比对, 结果记进第二层 `lineage.db` 的重算表, 让人先看差异再决定「采用」.

## 做法 (不另写一套聚合)

- `handlers/scrape.py::ScrapeHandler._handle` 里取 `sb = current_sandbox()` (`handlers/scrape_sandbox.py`). `sb is None` (所有普通刮削) 时行为与以前完全一样; 非空时:
  - 快照来自 `SourcesStore.current_movie_raw` (站集合以库里 `raw` 为准, 内容取来源库当前行, 再叠加 `_stale` / `_identity` / `_rescue` / `_restored_from` 标记; 来源库没有当前行的站退回库里的快照, 记进 `raw_only_sites`);
  - 所有站只用缓存: 不请求网站、不请求兜底站、不读 NAS 上的旧 NFO、不算 oshash / 文件见证里的磁盘部分;
  - 跑到「物化到 Resource」之前停下, 把算出的 `AggregatedMetadata` 等放进 `Sandbox.outcome`; 图片 / 预告 / 剧照地址要物化才定, v1 不比较 (`lineage/recompute.py::NOT_COMPARED_FIELDS`).
- 沙盒里的仓库是 `SandboxRepo` 代理: 只读方法 (前缀 `get_` / `list_` / `has_` / `count_` / `find_` / `load_` 与 `READ_METHODS`) 照常转给真仓库, 其余方法抛 `SandboxWriteBlocked` 并记入 `blocked_writes` (出现就是程序缺陷, 该片记 `failed`).
- 合同测试 `tests/handlers/test_scrape_sandbox_contract.py` 用 AST 检查: `_handle` 里每一处写操作 (仓库写方法、登记过的写函数、把 `self._repo` 交给未登记函数) 必须在 `if sb is None` 保护下, 或在「沙盒停点」之后. 新增写操作忘了挂保护, 测试就不过.

## 模型闸门 (`llm/offline.py`)

默认**不调模型**. 重算任务用 `offline_gate(OfflineGate(allow_calls=False))` 包住管线; 每个真正发模型请求的地方 (翻译、裁决、类别判定、分类查重、本机 Claude CLI) 在发出前先 `offline.check(label)`: 闸门不放行时记下标签 (`translate:title` / `adjudicate:plot` / `genre_judge` ...) 并抛 `ModelCallSkipped`, 调用点当作「没有答复」. 留存的答复 (译文缓存、裁决留存; 译文缓存**严格只认同一模型**) 在发请求之前就被复用, 不算需要模型. `tests/llm/test_offline_gate_contract.py` 用 AST 扫 `src/amane`: 凡调用 `model_request(` 或本机 CLI `ask` / `ask_answer` 的函数, 必须先 `offline.check`. 例外: `agent/` (助理对话与会话命名) 与 `api/` 不在刮削管线里, 不扫.

`allow_model_calls=true` 时闸门放行, 其余不变 (仍然只算不写).

## 任务 `RECOMPUTE`

载荷 `RecomputePayload`: `scope` = `all` / `metadata_ids` / `rule_change_id` (登记表里还没按该规则重跑的影片, 口径同 `lineage/rule_changes.py`) / `stale_since` (最近一次判定早于某时刻的影片), `allow_model_calls` (默认 false), `max_per_second` (默认 10), `batch` (默认 200), `run_id` / `after_id` (续跑).

- 按影片 id 升序分批; 每批结束写一次结果与进度 (`last_id`); 取消 / 中断后用 `run_id` 续跑, 沿用编号与计数, 从 `last_id` 之后接着做. 每部片之间 `sleep(1 / max_per_second)`.
- 单部片失败只记 `failed` (不影响其它); 比对只看「刮削会写进库」的文本 / 数值 / 名单字段, 名字类字段按 `match_key` 比较 (写法差异不算不同), 综合评分按当前评分设置重新派生. **锁定字段**单列为 `locked` (重算与采用都不会改它们), **需要模型才算得出的字段**单列为 `needs_model`, 都不计入 `changed`.
- 状态: `same` / `differs` / `needs_model` / `failed`.
- 只写第二层 `lineage.db` 的两张表 (只追加, 同一部片只留最新结果行): `recompute_runs` (一次运行一行, 进度变化追加新行取代旧行) 与 `recompute_results` (列含 `changed_fields`、`needs_model`、`locked_fields`、`blocked_side_effects`、`raw_only_sites`、`sources_only_sites`; `detail` 是 zstd JSON, 只有 `differs` 的有, 记 `{字段: {stored, candidate}}`). **不写** `field_values` / `identity_judgments`, 不写主库、NFO、图片, 不排任何后续任务 (含整理); `held_types` 里的 `organize` 不受影响.
- 并发 1, 与会改名 / 并入分类与演员的任务 (`FACET_NAMES_SYNC`、`FACET_DEDUP`、`ACTOR_DUP_MERGE`、`REVIEW_REJUDGE`) 互斥, 与刮削不互斥. 不在 `REQUEUE_REASONS` 里 (中断后不自动重排, 用 `run_id` 续跑).

## 接口

| 接口 | 说明 |
|---|---|
| `POST /api/recompute` | 提交; 同类任务在排队 / 运行时 409 |
| `GET /api/recompute/runs` | 运行列表 (状态、进度、各状态计数) |
| `GET /api/recompute/runs/{run_id}/results?status=&field=&page=` | 该次运行的逐片结果 (每部片只算最新一次的结果) |
| `GET /api/recompute/results/{metadata_id}` | 单片结果与逐字段差异 (`stored` / `candidate`) |
| `POST /api/recompute/adopt` | 对「当前结果为 differs」的片排普通刮削 `ScrapePayload(offline=True, no_organize=True)`; 其它片跳过 |

`ScrapePayload.offline`: 与沙盒同一份快照 (来源库当前行)、所有站只用缓存、不请求兜底站、模型闸门不放行, 但**正常写库、写第二层**; 这部片需要模型才算得出的字段会让这次刮削失败、什么也不写 (免得没译的原文盖掉库里的译文). 所以采用写出的值等于审过的候选值.

界面在「来源追溯」页最下面的「离线重算」一节: 发起 (范围、每秒几部、「允许调用模型」默认关并说明)、运行列表、按状态 / 字段筛选的结果表、逐字段差异展开、多选「采用 (只刮削, 不整理)」.

## 存量与验收

- 新增表随 `lineage.db` 打开时建立, 无存量需要迁移.
- 合入后先对约 100 部片试跑 (`scope=metadata_ids`), 核对: `blocked_side_effects` 只含预期项 (`record_sources`、`genre_canon_record`、`release_stale_locks`、`materialize_images`、`upsert_metadata`、`lineage_record`、`followups`、`note_translation_health` 等); 主库 `updated_at`、第二层 `field_values` / `identity_judgments` 行数、`sources.db` 快照行数与 `outputs.db` 行数前后不变; 爬虫与模型请求为零.
- 再全库跑 (`scope=all`), 差异清单交用户审后, 按字段挑选 `采用`.
