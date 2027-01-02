# 文件发现

> 入口: `src/amane/scheduler/`. 监视器线程与防抖见源码; 本文只写通道分流与 CloudDrive webhook 契约.
> 入库归属见 [data-model.md](data-model.md), 任务入队见 [task-system.md](task-system.md).

## 两条发现通道

`Library.ingest` 选择该库如何发现新文件; `automation=none` 时两条都不收事件.

| ingest | 事件源 | Observer |
|--------|--------|----------|
| `native` (默认) | watchdog observer (Windows 原生为 `watcher_win.WindowsObserver`) | 该库 `schedule` 到进程内**唯一** FileWatcher |
| `clouddrive` | `POST /api/webhooks/clouddrive` | **不** schedule, 避免 FUSE 挂载上没有 `FileCreated` 的 115 侧落盘被漏掉, 也避免与 webhook 双通道重复入库 |

`use_polling` 仍是进程级、仅作用于 native 库, 不能按库混用 FSEvents 与轮询.

Windows observer 依赖 watchdog 私有字段与 `stop()` 时序, 因此 `watchdog` 上限固定在 7 之前; 升到 7 必须删除该模块.

native 通道只在**库内**路径上认定索引失效: 监控根自身被删不触发清理 (watchdog 在读取目录失败时合成这类事件), 整库记录失效由 REFRESH 的 `remove` 模式处理.

(fork) 监控新登记了带番号的文件后, 过 5 秒重算一次只扫描库的同番号提醒 (期间到达的合并成一次, `handlers/scan_duplicates.py::request_scan_alert_rebuild_soon`), 不必等下次扫描或重启.

## 网络盘断开 (fork)

「看不到」不等于「已删除」. 两层各自独立, 改动其中一层时不得依赖另一层:

- **事件层**: 轮询用 `watcher_polling.py`, 读不到的路径沿用上次快照, 库根不可达则整趟作废、保留基线, 每个轮询间隔重试, 恢复后接着比较. 原生 observer 的线程在目录句柄作废后自行结束, 由 `FileWatcher.revive` 定期重新挂上; 失效期间的变化没有事件, 须由库扫描补上. 库根在启动时不可达同样照此恢复, 不影响其它库. 这只对 Windows 成立: inotify 不报告网络挂载上别处的改动, 挂载掉了线程也不结束, Linux 上的网络盘必须用轮询.
- **删行层**: native 通道的删除事件只进 `removals.py::RemovalQueue`, 核对后才删; 读不到与数量异常的留着重查 (只在内存, 重启后由扫描处理), 数量异常另发系统告警 `missing_files_held`.

凡以「磁盘上没有」为由删 `media_files` 行的路径 (监控、REFRESH 的 `remove`、CLEANUP、整理前清行) 必须经 `handlers/missing_files.py::judge_missing`, 禁止直接用 `Path.exists` 的假值删行. 依据的强弱由 `RemovalBasis` 区分: 只凭此刻看不到的 (CLEANUP 可由定时任务触发) 受数量上限约束, 库根变空时一行不删; 数量上限不约束 REFRESH 的 `remove`, 它由用户点名执行 (界面, 或智能体按用户的要求), 是确认大批删除的唯一出口, 不得由程序自动排入.

轮询把一个目录整个消失报成一条目录删除, 但目录里有文件移到别处 (改名、移走) 时只逐个报: 移动要逐个改路径, 比按前缀删除慢, 同时报会把还没改好路径的行删掉. 移动在服务端按先后逐个执行, 核对删除前先等它们改完.

(fork) 改名让**文件名解析出的番号**变了时 (改名前后两个名字解析结果不同, 且与行现在挂着的影片番号不同, 不分大小写; 没挂影片时比行上番号), 行按新番号重新认片: 改番号、解除原影片关联, 自动刮削的库排一次刮削; 行与文件属性 (字幕、手选排布、手动跳过) 保留; 旧番号还没开始的刮削取消, 指着旧影片的待审撤掉, 解绑前挂的影片记进改前改后记录 (`kind=media_file`). 解析结果没变、或改回影片自己番号的改名不动. 整理意图没收尾或转码换到一半时只改路径. 目标名上已登记着另一行时, 那一行只从原行继承指纹与版本标记. 新文件名本身没命中任何番号规则时 (解析器只是拿清理后的文件名或父目录顶数) 也不动: 保留原番号与关联, 告警栏记一条「改名后认不出番号」.

(fork) 换了目录的移动常被看成「删一个、多一个」(原生观察器、停机时移动后的启动补登记、扫描). 三处登记新文件前都先认一次 (`handlers/_common.py::find_moved_row`): 同库、大小相同、文件名相同、两个路径解析出的番号相同、原路径确认不在、行上记过指纹的指纹相同, 且只有一行符合 => 原来那一行改到新路径, 影片关联、手改番号、立体排布、整理记录照旧, 不重认番号也不重刮. 监视器同一轮里有同名删除时, 新文件不等自己的防抖窗口 (否则核对删除可能先把行删掉). 认不出的照旧按「删 + 建」: 跨媒体库移动、换目录同时改名、没有大小的行 (`.strm`)、复制后再删原件.

移动的目标路径已登记着另一行时, **不凭移动事件删任何一行**: 那一行可能就是这份文件 (整理或扫描先登记了), 也可能是用新文件原位替换, 它的刮削关联要留着. 两个路径都交给核对队列, 源路径确认不在才删它的行. 程序自己整理时也会接力改名 (A 挪到 B, Z 又挪到 A), 监控事后才报告 A→B, 因此改路径前还要核对这一行说的是不是移走的那份 (`WatcherService._still_in_place`). CloudDrive 通道不做这项核对: 本地挂载可能还没刷新, 磁盘上仍是移动之前的样子. 已知仍会丢一行刮削关联的情形: CloudDrive 库整理时接力三步以上 (A→B→C 且 Z→A) 而通知都在其后到达; 原生 observer 监控 SMB、改名来自别的机器而本机目录缓存未刷新.

webhook 的通知串行处理: 覆盖上传分「删 B」与「A 改名为 B」两次到达, 同时处理时删除会落到刚改过来的行上.

CloudDrive webhook 的删除与移出库是明确事件, 不核对磁盘 (本地挂载的目录缓存可能滞后); 只有库根自身的删除与改名被忽略, 以及本地挂载不可达时转入上述队列.

## CloudDrive 路径

Webhook 的 `source_file` / `destination_file` 是 CloudDrive **虚拟路径** (POSIX, 以 `/` 分段), 不是宿主挂载路径; Windows 上同样是这套 VFS 字符串, **不允许用本机 `pathlib.Path` 去解析**. `Library.cloud_path` 是该库根在 VFS 里的对应前缀, `ingest=clouddrive` 时必填; 本地 `Library.path` 仍是可扫描的挂载目录.

分流: 规范化后对所有 clouddrive 且 `automation≠none` 的库做最长 `cloud_path` 前缀匹配, 再按 posix 段拼到 `Library.path`. 创建 / 更新时拒绝与其它 clouddrive 库相同或互为前缀的 `cloud_path` (等长重复与嵌套均冲突). `mount_point_watcher` 的 `{mount_point}` 是宿主挂载点, 本通道不读.

native Observer 启动失败 (如 inotify 配额) 只停掉 FileWatcher, 已登记的 cloud 路由与 webhook 接收仍保留; `add_library` 热启动失败同样清掉未启动的实例, 不把 `_watcher` 留成半开状态. (fork) 监视没起来进告警栏 (键 `native_watch`, 热增删单个库的是 `native_watch:{库 id}`), 之后起来了或该库移除时撤掉.

## native 监控的后台建立

`WatcherService.start()` 只登记 cloud 路由并把 native 监控的建立排成后台任务, 立即返回, 应用启动 (bootstrap) 不等它. 原因: NAS 上 UNC 递归目录的 `FileWatcher.watch()` / `observer.start()` 实测可阻塞数分钟, 以前在事件循环里同步调用会让 `/api` 全部 502、worker 不认领.

- 阻塞调用跑在 daemon 线程里 (`_run_in_daemon_thread`), 结果回到事件循环. 不用 `asyncio.to_thread`: 默认线程池在关停时会被 `asyncio.run` 等待, 卡住退出.
- 所有 native 变更 (启动期建立、`add_library` / `sync_library` / `remove_library` 热增删) 经 `_native_lock` 串行, asyncio 锁 FIFO, 因此执行顺序等于提交顺序; 初始化期间的热增删排在初始化之后. 这几个方法仍是同步签名, 只负责提交任务, 不阻塞调用方 (路由先返回, 监控稍后生效).
- `stop()` 先置取消标志, 再取消所有排队 / 进行中的任务并停 watcher; 已卡在线程里的 `watch()` 无法打断, 线程在下一个库之前看到标志就收手, 不再起 observer 与防抖循环.
- 耗时日志: 每库 `library watch registered`、`native observer started`、`native watcher ready` (总用时); 超过 10 秒升为 warning.
- 库根不可达不算失败 (见「网络盘断开」). 其余启动失败走 `_log_observer_start_error` + `_abandon_watcher`, 后台任务里同样清掉未启动的实例. 其他异常记 error, 不影响应用.
- 测试要等后台任务完成时用 `await service.wait_native_ready()`.

## Webhook 载荷

端点在 `/api` 下, 鉴权与其它接口相同 (CloudDrive 模板把 `Authorization` 设为 `Bearer <AMANE_TOKEN>`). `data[]` 可批量, `action` 为 `create` / `delete` / `rename` (大小写不敏感), `is_dir` 可为 JSON 布尔或字符串 `"true"` / `"false"`, 未知顶层字段忽略. 处理在后台任务中执行, HTTP 立即 204, 避免 FUSE 子树扫描堵住 CloudDrive.

| 事件 | 行为 |
|------|------|
| 文件 create | `LibraryScan.classify` 为媒体则 `register_media_file` (已存在则跳过) |
| 目录 create | 防抖后对该子树 `scan_library` (只扫事件路径, 不是整库 REFRESH); `recursive=false` 的库只接受库根上的目录事件 |
| 文件 delete | 按本地路径删索引 |
| 目录 delete | 按路径前缀 (`path_key`) 删该库索引, 不遍历磁盘; 库根自身忽略 |
| 文件 rename | 更新路径; 源不在索引则按目标登记; 跨库则删源索引并在目标库登记 |
| 目录 rename | 前缀改写索引路径; 移出库当删除, 移入库与目录 create 同一批防抖后再扫; 跨库按目标库规则重新分类 |

目录事件可能早于目录缓存列出文件, 因此扫描前等待 `watcher.debounce_seconds`; 防抖结束后按**当前** `_cloud_routes` 重算本地路径 — 库已删除、或 `cloud_path` / recursive 已不再覆盖该目录则跳过. 文件级事件与目录展开重叠时靠路径 UNIQUE 与「已登记则跳过」幂等. 目录跨库 rename 按目标库的 recursive / glob / 文件黑名单 / 预告片 / 大小规则重新判定, 不接受的文件只删源索引、不写入目标库.

本机经 FUSE 写入仍会推文件级 webhook, 该库不挂 Observer, 只经由这一条. CloudDrive 完全不推送的变更此通道看不见, 仍可用 REFRESH.
