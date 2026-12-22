# 第三层: 成果清单 (outputs)

第三层是「写进 Emby 的成果」: amane 往媒体库路径写过什么 (整理后的视频、NFO、图片、strm / 软链接、字幕), 什么时候、哪个任务、哪部片、写出来时长什么样. 清单一直在记 (测试模式开或关都记), 为的是事后核对 NAS 现状、知道某个文件是哪次哪套数据生成的. 第一层见 `sources.db`, 第二层见 [lineage.md](lineage.md).

## 与测试模式账本的关系

测试模式账本 (`library/journal.py`) 只在测试模式开着时记, 为的是撤回, 撤回或清空后就没了. 成果清单是另一份记录, 只追加、不为撤回服务: 测试模式撤回时, 清单**追加**行 (不删旧行), 当前行按撤回后的磁盘实况与磁盘一致 (见「撤回」). 两者的路径规范化口径一致 (`utils.path.path_key`: NFC + normcase + normpath), 账本序号记在清单的 `journal_seq` 列.

已知边界: 比较键做了 NFC, 在区分 Unicode 规范化形式的文件系统 (Linux) 上, NFC 与 NFD 写法不同的两个文件会并成一个键, 同一路径只有一条当前行; 这与账本的口径一致, 不另外处理. 目录子行的前缀查询 (`current_under`) 在 SQLite `LIKE` 之后再按键的前缀精确筛一遍 (`LIKE` 对 ASCII 不分大小写, 而 Linux 上 `/lib/Film` 与 `/lib/film` 是两个目录), 子行相对路径含 `..` 的一律丢弃.

## 存储

独立 SQLite `outputs.db` (数据目录下, 与 `lineage.db` 同类): 不经 Alembic, 表结构版本用 `PRAGMA user_version` 自管 (现为 2, 见下「依据 (schema v2)」), 「数据」页归「其他数据」(受保护, 不可清), 同步 `sqlite3` 单连接加锁 (`library.outputs.OutputsStore`), WAL, 首次有东西要记才建文件, 只读接口在文件不存在时给空且不建文件. 打开走 `sources.safeopen` 的预检与退避; 打不开时写盘照常, 记不进的次数计入 `unrecorded` (见下).

`outputs` 表 (一行是一次写盘动作):

| 列 | 含义 |
|---|---|
| `id`, `at` | 行号; 写入时间 (UTC) |
| `path`, `path_key` | 规范化的绝对路径 (折叠 `..`、去 Windows 扩展长度前缀); 比较键 |
| `library_id`, `library_root`, `root_key` | 所属库 (调用点没给时按库根补; 启动与核对时登记库根). 整理的源侧 `move_out` 行按**源路径所在的已登记库根**记库, 推断不出才用调用方的库根与归属上下文; 目录子行保留各自原来的库 |
| `kind` | nfo / poster / fanart / thumb / extrafanart / actor_image / trailer / subtitle / video / link / strm / other (调用点传, 否则按文件名推断) |
| `action` | create / replace / move_in / move_out / remove / undone |
| `from_path`, `to_path` | 挪动的来源与去向 |
| `metadata_id`, `media_file_id`, `number` | 归属 (由 `output_owner` 上下文或 `@owned_by` 装饰器提供; 没设置时为空, 不报错). `@owned_by` **整体替换**外层归属 (不合并, 未绑定元数据的文件不会继承外层别的片的 id 与番号), 取归属出错时回退为无归属; `output_owner` 没给的字段沿用外层; `move_in` 行没设上下文时继承源行的归属 |
| `task_id`, `code_version`, `test_mode`, `journal_seq` | 哪个任务、哪个版本的代码、测试模式开没开、账本序号 |
| `entry`, `size`, `mtime_ns`, `sha256`, `link_target` | 写出时的指纹: 文件 / 链接 / 目录; 大小; 修改时间; 哈希 (不超过 `journal.HASH_LIMIT_BYTES`); 链接目标 |
| `content` | zstd 压缩的原文, 只存 NFO / strm / 字幕且不超过 256 KB (核对时据此给差异摘要) |
| `note` | 备注 (半成功、写入失败后留下的半成品、purge 原因、测试模式撤回等) |
| `superseded_by`, `superseded_at` | 被哪一行取代 (空 = 当前行) |

同一路径 (`path_key`) 永远只有一条当前行 (唯一索引 `ux_outputs_current ... WHERE superseded_by IS NULL`): 追加新行时在一个事务里把旧当前行标成被取代、插入新行、回填指针. `output_checks(output_id, checked_at, task_id, status, detail)` 记核对任务对每一行的最近一次结果 (upsert).

## 记录点

记录放在**磁盘动作成功之后**、`journal.done` 之前; 动作中途出错按实况记: 挪动抛异常但目标新出现记 `move_in` 并注明「半成功」, 非测试模式下写入失败留下半成品记 `create` 并注明. 所有 `record_*` 吞掉异常: **记清单失败绝不会让写盘失败**, 只记 ERROR 日志 (前 10 次逐条, 之后每 100 次一条)、`unrecorded` 计数加一、往 `outputs.unrecorded.jsonl` 追加一行 (在锁内追加, 重启后计数不丢). 「数据」页显示「上次核对以来 N 次 (累计 M 次)」: 每次核对把当时的累计数记进任务结果, 之后新增的才算「上次核对以来」, 所以核对一次就清零 (`GET /outputs/summary` 的 `unrecorded_since_check`). 外部进程长时间锁住 `outputs.db` 时, 一次写入等满超时 (默认 1 秒) 失败后 10 秒内的写入直接放弃 (照样计数进备忘), 免得每次写盘都白等.

- `fsops.create / move / remove / remove_tree / purge`: 整理视频、strm / 软链 (`organize/link.py`)、图片 (`handlers/file._write_into_library`)、字幕与 bif (经 `execute_organize`)、回收 / 清理.
- 回收目录 `.amane_trash` 与测试模式存放处 `.amane_undo` 里的东西不是成果: 挪进去只在原路径记 `remove` (`to_path` 是去向), 挪出来只在新路径记 `move_in`; 永久清理 (`purge`) 只发生在这两个目录里, 不记行 (原路径那行 `remove` 的 `to_path` 已指向回收位置). 挪进去时只 `lstat` 判断是不是目录, 不读文件内容.
- 目录被挪走或删除时, 清单里该目录之下的当前行逐条跟着记.
- 撤回 (`library/undo.py`): UNDONE 后对被改动的路径追加行, **按撤回后的磁盘实况**: 路径上没东西 → `undone`; 有东西 (撤回把原件放回来了) → 在该路径的历史行里从新到旧找「应有东西」的行 (跳过本条账本条目自己写的行), 指纹 (大小 + 哈希, 或链接目标, 或「是目录」; 按指纹匹配, 不按序号比) 与磁盘一致就追加一行复制它 (带原文与归属, 备注「测试模式撤回: 恢复为撤回前的成果」), 找不到才 `undone`. 例如测试模式关着时写的 NFO, 开着测试模式删除 / 覆盖、再撤回, 当前行恢复成那条真成果. 目录条目对它之下本条目写过的子行同样处理: 目录整体挪动撤回时, 目标下的子行记 `undone`, 源下的子行按上面规则恢复. 性能: 路径的历史里没有「应有东西、且不是本条账本条目写的」行时不给磁盘上的文件算指纹 (整理 MDCx 旧库再撤回, 放回来的原件不会被整份读一遍); 子行只对目录查 (上一行是目录, 或磁盘上现在是目录).
- 少数不经 `fsops` 的原地覆盖写 (关闭测试模式时 NFO 临时文件改名顶替) 写成功后调 `record_write`: `media/nfo_marks.py`、`media/movie_nfo.py`、`media/nfo.py` (后者把「原来有没有」判断、写入、记录放在同一个线程里, 写完与记录之间被取消也不会漏记). `nfo_marks` 写失败后把备份放回原名也经 `fsops.move`.
- 启动对账补删源文件 (`handlers/file.py` 的整理意图对账) 不经 `fsops`, 删成功后补记这次挪动.
- 有意不记: `organize/worklog.py` 的库根工作日志; `library/recycle.py` 回收目录内部元数据; 弃置的 rar 压缩包 (在库外「等待上传文件夹」); 写数据目录的东西 (`resources` 缓存、旧 NFO 留存); `.amane-part` 临时文件.

## 核对任务 `OUTPUTS_CHECK`

`POST /outputs/check` 提交 (同类任务只许一个, 已有时 409). 只读、对 NAS 限速 (`max_per_second`, 默认 20, 范围 1 ~ 200; 一次读一个文件), 可按库 / 影片 / 种类缩小范围. 只核对清单里「应有东西」的当前行 (`create` / `replace` / `move_in`). 每行得到状态:

| 状态 | 含义 |
|---|---|
| `ok` | 一致 |
| `missing` | 丢了 |
| `modified` | 被改了: 大小或哈希不同; 大文件 (无哈希) 只比大小与修改时间 (容差同账本); 有原文的给差异摘要 |
| `replaced` | 被换了: 文件变成链接 / 目录, 或反过来 |
| `unreadable` | 读不了: 库根不可达 (NAS 掉线) 时整库记此状态, 不误报「丢了」. 核对中途掉线同样处理: 读到「路径不存在」(Windows 网络路径断开在 Python 里就是 `FileNotFoundError`) 时先不带缓存重探库根 (行没记库根的, 如无库根的 strm / 软链、`.nfo.bak`, 探路径的盘符根或 `\\server\share\`), 探不到记 `unreadable` 并把这个根标成不可达, 后面的行直接 `unreadable` |

任务不修复、不改 NAS; 结果与明细落进 `output_checks`, 「数据」页与影片详情页可查看. 任务结果里的问题明细最多 200 条、每条说明最多 300 字, 完整说明留在 `output_checks` (「数据」页「问题明细」分页查看, 走 `GET /outputs?check_status=problem`). strm 的原文可能带签名或令牌 (`strm_content_template`), 差异摘要只给增删行数, 不列内容.

**读文件的副作用**: 核对要读文件内容 (哈希、差异摘要), 客户端避免不了让 NAS 按 DSM 的设置更新访问时间 (atime); 读文件还可能与同一时刻的改名撞上共享冲突 (Windows / SMB), 所以 `OUTPUTS_CHECK` 与会改名 / 挪动库内文件的任务 (整理、删除、弃置、撤销弃置、遗留清理、测试模式撤回) 两两互斥 (`scheduler/worker.py` 的 `MUTUALLY_EXCLUSIVE_TYPES`, 成对写而不并成一组, 免得整理与删除同时在跑时把整理自己也挡住): 核对在跑时这些任务留在队列里, 反之核对等它们跑完. 核对一大个库要跑很久, 期间整理会排队. 同样的成对互斥还有会在库里原地替换 / 清理文件的 `POSTER_UPSCALE`、`NFO_FIELD_SYNC`、`NFO_TAG_REPAIR`、`DISCARD_MOVIE_NFO`、`SCAN_INVALID`, 以及刷新 (`REFRESH`, 里面有清理). 局限 (与 `FACET_NAMES_SYNC` / `FACET_DEDUP` 互斥组相同): 互斥只看当前 worker 在跑的任务, 热重载期间正在退役的旧 worker 手上的任务不计入, 这段时间核对可能与它们重叠一次.

## 依据 (schema v2)

`outputs.db` 升到 v2: 种类为 `nfo` 的 create / replace 行多记「写出时依据什么」, 列 `basis_*`: 当时的判定号 (`basis_judgment_id`)、值汇总 (`basis_values_digest`) 与各字段哈希 (`basis_fields`, JSON)、来源摘要 (`basis_sources_digest`, 当前判定下 accepted / demoted 站的 `(site_key, payload_sha256)` 排序哈希)、设置指纹 (`basis_settings`, `NFO_RENDER_SETTINGS` 各项与 `NFO_RENDER_VERSION`) 与 `basis_partial`. 升级只 ALTER TABLE 补列 (可重复执行; 只吞「重复列」错误, 补完后重查 `table_info`, 缺列就抛错、`user_version` 不改), 旧行依据为空 (过期检查记 `no_basis`), 下次整理重写 NFO 时补上.

- **回退**: 旧代码遇到 `user_version = 2` 会拒绝打开 outputs.db; 回滚代码前要手动把它改回 1 (`PRAGMA user_version = 1`, 多出来的 `basis_*` 列与 `output_staleness` 表旧代码不认也不碍事).
- 取值口径: **主库 `Metadata` 当前值** (演员取按 `male_actors` 与演员性别过滤后的名单, 与写出的 `<actor>` 一致) (NFO 实际从它渲染), 字段集合 `media/nfo.py::NFO_BASIS_FIELDS`; 合同测试 `tests/media/test_nfo_basis_contract.py` 保证集合内任一字段变渲染必变、集合外字段 (除 `NFO_SCORE_INPUTS`: 评分由 rating / user_rating / scores 合成) 变渲染不变; 改渲染口径要同步改集合或升 `NFO_RENDER_VERSION`.
- 写入点: 整理 / 写盘 (`handlers/file.py`) 写 NFO 前 `lineage/basis.py::basis_for` 算依据并用 `output_owner(basis=...)` 带进成果清单. 第二层不可用或读失败时 `basis_for` 返回 `None`, 写盘照常, 依据为空 (记依据不得挡写盘).
- 就地补丁 (评分 `nfo_rating`、分类改名 `nfo_field_sync`、弃置标记 `discard`; 其它入口走通用继承) 用 `output_owner(basis_patch={字段: (改前哈希, 改后哈希)})`: 新行继承同路径上一行的依据, 只有上一行该字段的哈希等于改前哈希时才更新为改后哈希 (补丁前就已过期的字段补丁后仍报过期), 重算汇总, 标 `basis_partial = 1`. 分类改名的改前哈希是把改名倒回去算的 (多个旧名合并成一个新名时倒推不出, 保守地保留旧哈希, 即仍报过期); 评分补丁是整段重写, 改前为 `None`, 无条件更新.

## 过期检查 `OUTPUTS_STALE_CHECK`

`POST /outputs/stale-check` 提交 (同类只许一个, 已有时 409); `GET /outputs/stale?status=` 分页看逐条结果 (`needs_rewrite` = `stale_values` + `stale_settings`). 只读 `outputs.db` / `lineage.db` / 主库, **不读 NAS** (所以不与整理等互斥), 不改文件, **不排整理** (整理只由用户本人发起). 自动重跑 (规则登记、模型恢复后的补算) 整串做完会自动排一次全量检查 (`scheduler/outputs_stale_auto.py`); 自动入口合并 / 改名后只查受影响的片 (载荷 `metadata_ids`, `handlers/nfo_follow.py`), 不写媒体库. 每份当前 NFO 得到状态 (`lineage/basis.py::classify`), 写进 `output_staleness`:

| 状态 | 含义 |
|---|---|
| `current` | 值、设置、来源都与写出时一致 |
| `stale_values` | 依据里的字段哈希与主库现值不同, `changed_fields` 列出哪些字段; 需要重写 |
| `stale_settings` | NFO 设置或渲染版本变了; 需要重写 |
| `sources_changed_only` | 值没变、只有来源快照摘要变了: 只提示, 不算过期 |
| `no_basis` | 写出时没记依据 (早于本功能, 或当时读不到第二层) |
| `metadata_gone` | 影片已不在主库 |
| `lineage_unavailable` | 第二层读不到, 无法比对来源 |

界面: 待处理页「成果清单」卡片有「检查 NFO 是否过期」按钮、按状态计数, 展开「需要重写」列片与变了的字段 (链接到片库, 不自动排整理); 影片详情「已写到 NAS」的 NFO 行带「需要重写: 标题、标签」标记. 建议在用户第一次落盘之后再跑 (此前所有行都是 `no_basis`).

## 接口与界面

`GET /outputs` (按影片 / 库 / 种类 / 核对状态过滤, `include_history` 含历史行, `present_only` 只列应有东西的当前行)、`GET /outputs/summary`、`POST /outputs/check`, 见 [api.md](api.md). 前端: 待处理页「成果清单」卡片 (总条数、上次核对以来没记进清单的次数、最近核对结果、问题明细分页、发起核对), 影片详情「已写到 NAS」折叠表 (只列现在应在 NAS 上的当前产物, 带写它的任务号). 清单未启用时列表与汇总返回空, 不报错. 「上次核对以来的未记次数」(`unrecorded_since_check`) 的基线是最近一次**全库**核对 (没带 `library_id` / `metadata_id` / `kind`) 时的累计数: 只核对一部片 / 一个库 / 一种成果的核对没看过别处, 不清零基线; 没做过全库核对时等于累计数. 增 / 删 / 改库路径 (接口与代理工具) 后会重读库列表并刷新清单的库登记 (`refresh_library_registry`), 此后按库根补库 id 与新库一致.
