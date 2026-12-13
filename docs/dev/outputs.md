# 第三层: 成果清单 (outputs)

第三层是「写进 Emby 的成果」: amane 往媒体库路径写过什么 (整理后的视频、NFO、图片、strm / 软链接、字幕), 什么时候、哪个任务、哪部片、写出来时长什么样. 清单一直在记 (测试模式开或关都记), 为的是事后核对 NAS 现状、知道某个文件是哪次哪套数据生成的. 第一层见 `sources.db`, 第二层见 [lineage.md](lineage.md).

## 与测试模式账本的关系

测试模式账本 (`library/journal.py`) 只在测试模式开着时记, 为的是撤回, 撤回或清空后就没了. 成果清单是另一份记录, 只追加、不为撤回服务: 测试模式撤回时, 清单**追加** `undone` 行 (不删旧行), 当前行与磁盘一致. 两者的路径规范化口径一致 (`utils.path.path_key`: NFC + normcase + normpath), 账本序号记在清单的 `journal_seq` 列.

## 存储

独立 SQLite `outputs.db` (数据目录下, 与 `lineage.db` 同类): 不经 Alembic, 表结构版本用 `PRAGMA user_version` 自管 (现为 1), 数据管理页归「其他数据」(受保护, 不可清), 同步 `sqlite3` 单连接加锁 (`library.outputs.OutputsStore`), WAL, 首次有东西要记才建文件, 只读接口在文件不存在时给空且不建文件. 打开走 `sources.safeopen` 的预检与退避; 打不开时写盘照常, 记不进的次数计入 `unrecorded` (见下).

`outputs` 表 (一行是一次写盘动作):

| 列 | 含义 |
|---|---|
| `id`, `at` | 行号; 写入时间 (UTC) |
| `path`, `path_key` | 规范化的绝对路径 (折叠 `..`、去 Windows 扩展长度前缀); 比较键 |
| `library_id`, `library_root`, `root_key` | 所属库 (调用点没给时按库根补; 启动与核对时登记库根) |
| `kind` | nfo / poster / fanart / thumb / extrafanart / actor_image / trailer / subtitle / video / link / strm / other (调用点传, 否则按文件名推断) |
| `action` | create / replace / move_in / move_out / remove / undone |
| `from_path`, `to_path` | 挪动的来源与去向 |
| `metadata_id`, `media_file_id`, `number` | 归属 (由 `output_owner` 上下文或 `@owned_by` 装饰器提供; 没设置时为空, 不报错) |
| `task_id`, `code_version`, `test_mode`, `journal_seq` | 哪个任务、哪个版本的代码、测试模式开没开、账本序号 |
| `entry`, `size`, `mtime_ns`, `sha256`, `link_target` | 写出时的指纹: 文件 / 链接 / 目录; 大小; 修改时间; 哈希 (不超过 `journal.HASH_LIMIT_BYTES`); 链接目标 |
| `content` | zstd 压缩的原文, 只存 NFO / strm / 字幕且不超过 256 KB (核对时据此给差异摘要) |
| `note` | 备注 (半成功、写入失败后留下的半成品、purge 原因、测试模式撤回等) |
| `superseded_by`, `superseded_at` | 被哪一行取代 (空 = 当前行) |

同一路径 (`path_key`) 永远只有一条当前行 (唯一索引 `ux_outputs_current ... WHERE superseded_by IS NULL`): 追加新行时在一个事务里把旧当前行标成被取代、插入新行、回填指针. `output_checks(output_id, checked_at, task_id, status, detail)` 记核对任务对每一行的最近一次结果 (upsert).

## 记录点

记录放在**磁盘动作成功之后**、`journal.done` 之前; 动作中途出错按实况记: 挪动抛异常但目标新出现记 `move_in` 并注明「半成功」, 非测试模式下写入失败留下半成品记 `create` 并注明. 所有 `record_*` 吞掉异常: **记清单失败绝不会让写盘失败**, 只记 ERROR 日志 (前 10 次逐条, 之后每 100 次一条)、`unrecorded` 计数加一、往 `outputs.unrecorded.jsonl` 追加一行 (重启后计数不丢); 数据管理页与核对结果显示「有 N 次没记进清单」.

- `fsops.create / move / remove / remove_tree / purge`: 整理视频、strm / 软链 (`organize/link.py`)、图片 (`handlers/file._write_into_library`)、字幕与 bif (经 `execute_organize`)、回收 / 清理.
- 回收目录 `.amane_trash` 与测试模式存放处 `.amane_undo` 里的东西不是成果: 挪进去只在原路径记 `remove` (`to_path` 是去向), 挪出来只在新路径记 `move_in`; 永久清理记一行 `remove` (备注 `purge: <原因>`).
- 目录被挪走或删除时, 清单里该目录之下的当前行逐条跟着记.
- 撤回 (`library/undo.py`): UNDONE 后对被改动的路径追加 `undone` 行.
- 少数不经 `fsops` 的原地覆盖写 (关闭测试模式时 NFO 临时文件改名顶替) 写成功后调 `record_write`: `media/nfo_marks.py`、`media/movie_nfo.py`、`media/nfo.py`.
- 有意不记: `organize/worklog.py` 的库根工作日志; `library/recycle.py` 回收目录内部元数据; 弃置的 rar 压缩包 (在库外「等待上传文件夹」); 写数据目录的东西 (`resources` 缓存、旧 NFO 留存); `.amane-part` 临时文件.

## 核对任务 `OUTPUTS_CHECK`

`POST /outputs/check` 提交 (同类任务只许一个, 已有时 409). 只读、对 NAS 限速 (`max_per_second`, 默认 20, 范围 1 ~ 200; 一次读一个文件), 可按库 / 影片 / 种类缩小范围. 只核对清单里「应有东西」的当前行 (`create` / `replace` / `move_in`). 每行得到状态:

| 状态 | 含义 |
|---|---|
| `ok` | 一致 |
| `missing` | 丢了 |
| `modified` | 被改了: 大小或哈希不同; 大文件 (无哈希) 只比大小与修改时间 (容差同账本); 有原文的给差异摘要 |
| `replaced` | 被换了: 文件变成链接 / 目录, 或反过来 |
| `unreadable` | 读不了: 库根不可达 (NAS 掉线) 时整库记此状态, 不误报「丢了」 |

任务不修复、不改 NAS; 结果与明细落进 `output_checks`, 数据管理页与影片详情页可查看.

## 接口与界面

`GET /outputs` (按影片 / 库 / 种类 / 核对状态过滤, `include_history` 含历史行)、`GET /outputs/summary`、`POST /outputs/check`, 见 [api.md](api.md). 前端: 数据管理页「成果清单」卡片 (总条数、没记进清单的次数、最近核对结果、发起核对), 影片详情「已写到 NAS」折叠表.
