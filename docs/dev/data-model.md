# 数据模型

> 表结构、字段类型、便捷属性见 `src/amane/db/models.py`. 本文记录所有权、生命周期、可写字段与仍生效的禁止事项.

## 数据所有权

**SQLite 是唯一数据源**, NFO / 海报 / fanart 等磁盘文件是从 DB 派生的副产物 (兼容 Emby / Jellyfin / Kodi). 重建顺序为 DB → 派生文件, 不反向; 不允许从 NFO 反推 Metadata. 唯一例外是旧 NFO 导入 (`ScrapePayload.legacy_nfo`, 必须带视频): 视频旁的旧 NFO (`.nfo.bak` 优先) 不入字段链, 而是在聚合后与网上结果逐字段比对 (`aggregate/reconcile.py`), 冲突按字段分流: 发行日期与 `nfo_import.order_fields` 里的字段由规则定值 (`Verdict.RULED`, 不问大模型、不加锁, 记一行「规则:」自动裁决), 其中 `order_fields` 的字段按剔除 `local_nfo` 之前的 `content_routes` 顺序比旧 NFO 与网上来源的先后 (`reconcile.OrderRule`); 其余字段交 `llm/adjudicator.py` 裁决, 把握不足的进 `nfo_field_reviews` 待人工并暂取 NFO 值 (重刮替换该表时 `MANUAL` 行原样保留); 旧 NFO 导入不加锁 (旧 NFO 只是排在最后的第一层来源, 裁决是第二层记录, 每次按当前规则重算), 只有用户加的锁才锁住字段; 没读旧 NFO 文件的刮削 (没带文件、没开自动读取、文件读不到) 改用库里存的 `raw["local_nfo"]` 快照走同一套比对 (`ScrapeHandler._import_nfo_snapshot`): 网上没有的字段仍取旧 NFO 的值, 冲突字段已有判定行且两边的值没变的沿用原判定 (`legacy_nfo.memo_from_reviews`, 不再问大模型), 只有新出现的冲突才裁决 (理由为空的待审行与 `MANUAL` 行不沿用: 前者与带文件导入一样重新裁决、没有大模型就照旧待审; 后者解锁后交还给程序按当前规则取值, 用户锁着的字段不进比对; 沿用「多数站的值」要这次还算得出多数站的值), 不问身份、不更新身份待审、不解锁、不清行; 比对在 `result.metadata` 的深拷贝上做, 出错时退回普通刮削、`result` 原样, 只补上网上没有的旧 NFO 独有字段 (`_fill_from_snapshot`); 带 Amane 标记的 `movie.nfo` 副本不当旧 NFO (`find_legacy_nfo`); 普通 NFO 没有作者标记, 整理后新目录里只剩本程序写的 NFO 时仍会被当旧 NFO (未解决); 例外 (`ScrapeHandler._release_stale_locks`, 写库前解锁, 经 `Repository.release_stale_locks` 在写事务里重读再解; 有用户证据的锁不解): 标题目标语言为日文、本次标题有假名, 而库里的标题含 U+FFFD / 只可能是中文的写法 / 恰是翻译缓存里某条标题译文 (旧译文; 用户手改的纯汉字日文标题不满足, 保持锁定; `TranslationCache` 打开时清掉含 U+FFFD 的译文). 聚合取标题时 U+FFFD 候选一律跳过, 目标语言为日文时只可能是中文的写法 (`utils/language.py::looks_chinese_not_japanese`) 也跳过, 全链无合格候选才兜底. 旧 NFO 的标签导入前先过 `parsing/generated_tags.py`: 文件属性标记 (按 `nfo.tags` 当前与默认写法, `{value}` 当通配)、「名: 值」伪标签、番号前缀、促销活动名丢弃 (它们由整理按实际文件生成, 不是影片类型), 旧 MDCx 拼坏的 `X·4P` 拆成 X 与 `3P・4P`; 其它站点的标签不受影响, 已入库的由 `NFO_TAG_REPAIR` 按同一口径清理. 编排在 `handlers/scrape.py::ScrapeHandler._import_legacy_nfo`, 取值规则在 `handlers/legacy_nfo.py::apply_import`. NFO 原地补丁 (`media/nfo_marks.py`) 只增删文件相关类别 (分辨率 / 帧率 / 中文字幕) 的标签与 `format3d`, 其它字节不变, 经临时文件原子替换; 分辨率 / 帧率读不出与 3D 格式未知 (`handlers/_common.py::effective_format3d` 返回 None) 时不碰已有值, 只有手动设为 NONE 才删 `format3d`; 分辨率与帧率标签只认取值落在该类取值域内的; 标签的写入位置与写法由 `nfo.tags` 按类别配置, 整理写 NFO 与补丁共用. 同文件的 `patch_nfo_rating` 只就地改 `<rating>` (没有则插在最后一个 `<actor>` 之后, 其次 `<runtime>` 之前), 值为生效分的两位小数, 与 NFO 定位、备份与原子写入同口径 (`handlers/nfo_rating.py::update_nfo_rating`, `POST /media/batch/update-nfo-rating`); 只由用户手动触发, 评分变化不自动重写 NFO.

实体边界:

| 实体 | 角色 | 唯一键 |
|------|------|--------|
| `MediaFile` | 磁盘上视频文件的索引 | `path` UNIQUE (**NFC**; 目录列出的 NFD 与 NFC 是同一路径) |
| `Metadata` | 番号级聚合元数据 | `(number, variant)` UNIQUE (`number` **大小写不敏感**, 存库保留首次写入的原始大小写; `variant` 见下) |
| `Resource` | URL 级下载缓存 | `url` UNIQUE |
| `Task` | 持久化任务队列 | `id` |
| `TaskGroup` | 一次请求一行的任务分组 (`tasks.group_id` 归属, 无外键; 常驻 `loose` 组收零散任务, `history` 组收迁移前的存量; `sqlite_autoincrement` 不复用 id; 三张审核表 `identity_reviews` / `duplicate_reviews` / `series_folder_reviews` 的 `group_id` 记下拦下整理的组, 供「等审核」聚合与放行后回组), 见 [task-system.md](task-system.md) | `id` |
| `Library` | 媒体库: 根目录 + 路径模板 + 整理方式 + 自动化级别 | `id` |
| `Feed` | 远程 RSS / Atom 发现源 (间隔与刮削属性按源绑定; 分组是字符串伪路径, 不建目录表) | `url` UNIQUE |
| `FeedItem` | 某源曾见过的条目 (去重 + 历史 + 阅读器正文快照) | `(feed_id, item_key)` UNIQUE |
| `Schedule` | cron 触发器 | `id` |
| `Actor` / `Director` | 人物一等实体 (`Actor` 承载人物元数据; `Director` 预留) | `name` UNIQUE |
| `Tag` / `Studio` / `Publisher` / `Series` | 爬取侧分类目录 | `name` UNIQUE |
| `UserTag` | 用户自定义标签 (与爬取 `Tag` 隔离) | `name` UNIQUE |
| `Comment` | 绑定于 Metadata 的用户评论 | `id` |

`MediaFile` 与 `Metadata` 解耦: **Metadata 是一等公民** (用户直接管理的番号级条目), 有效性不依赖本地文件; `MediaFile` 是磁盘视频的索引, 能对应到某条 Metadata 时以多对一绑定 `metadata_id`. `metadata_id IS NULL` 的文件 (解析失败 / 尚未刮削) 与**没有任何 MediaFile 的 Metadata** (by-number 刮削、只囤元数据) 都是常态, 不是待清理的对象.

同号可以是两部不同的片, 此时各建一个条目 (**兄弟条目**), 显示的番号都不变; 兄弟条目只在用户于重复审核里选「是两部不同的片」后建立, 刮削与整理不会自行拆分: `variant` 区分它们, 空串是主条目 (所有存量条目), 拆出的条目取年份 (`"2009"`) 或序号 (`"2"`, 年份未知或已被占用时), 规则在 `db/siblings.py`. `variant` 只在内部用: 不进对外 PATCH, 不写入 NFO 与文件名, 详情接口只读返回, 详情页在番号旁小字显示. 按番号查条目一律带 variant (`get_metadata_by_number(number, variant="")` / `upsert_metadata(..., variant="")`), `list_metadata_by_number` 取全部兄弟条目. 刮削从文件绑定推出 variant (无文件的按条目重刮用 `ScrapePayload.variant`); 没有兄弟条目的番号, 刮削 / 整理 / 查重与以前逐字一致. 同号有兄弟条目时刮削带 `SearchQuery.hint` (年份 / 片商 / 演员 / 标题, 取自文件旁的旧 NFO, 无法读取时取条目已有的值): DMM 在候选页里选取与 hint 吻合的一页, r18dev 在同号多行里选取发行年份相符 (没有就差一年) 的一行, 聚合层 (`aggregate/engine.py::_contradicts_hint`) 排除年份差一年以上、差一年而片商与演员都对不上、或汉字 / 假名演员名无交集的站点结果 (`crawlers/hint.py`; 跨年发售常差一年) (按没找到处理), 全部排除时以旧 NFO 单站聚合, 不报失败. 整理目标被兄弟条目的文件占用时, 目标路径里由 `{number}` 渲染出的目录那一段替换为「番号 (variant)」重算 (`resolve_paths(number_dir=)`), 仍被占用才记冲突.

类型 (`content_type`) 是**番号的属性**, 落在 `Metadata`: 只在条目创建时落定 (有发现路径时随其路径关键词, 否则只依据番号), 番号不可改, 因此不随文件增删或后续刮削漂移; 它决定刮削路由, 也供「类型」筛选与有码 / 无码角标使用, 不进对外 PATCH. `ContentType.chinese` 是国产, 不是中字.

`MediaFile.duration` 是容器头读到的实际时长 (秒; 空表示没读过或读不出), 登记 / 库扫描 / 更新文件标记写入, 存量由 `VIDEO_INFO_BACKFILL` 补读, 用于对照 `Metadata.runtime` 的片长核对 (见 [task-system.md](task-system.md) 片长核对). `IdentityReview.kind` 区分来源 (`nfo` 旧 NFO 身份核对 / `duration` 一份副本的片长不符), 唯一键 `(media_file_id, kind)`, 同一个文件可以同时有两条; `verdict = DURATION` 对应 `kind = duration`.

文件相位落在 `MediaFile`, 登记与路径变更时解析, 不纳入对外 PATCH. `mosaic` 是 **path 的投影**; `definition` 是**有效分辨率**, 口径只在 `parsing/file_info.py::effective_definition`: 有实测宽高 (`video_width` / `video_height` / `video_frame_rate`, 登记时读容器头, 库扫描对尚无实测值或文件大小变了的行补读, 读不出为空 (已有的值保留), 改 path 时清空) 取分档结果, 否则取文件名标记. 「更新文件标记」(`handlers/file_marks.py`) 经 `handlers/_common.py::refresh_video_info` 重读视频信息与外挂字幕; 2D 按 `max(短边, 长边 * 9 / 16)` 分 4K / 1080p / 720p / 480p (宽银幕片源不被黑边拉低), VR 条目 (`Metadata.vr`, 绑定 / 解绑 / 合并条目与手动立体排布变化时由 `db/repos/media.py::sync_definition` 重算; 标签手动编辑与分类规则改名合并不重算, 整理与更新文件标记经 `handlers/_common.py::sync_effective_definition` 按当前状态现算并写回) 按整幅宽度分 8K / 6K / 5K / 4K, 低于 4K 时按单眼高度分档. 5K / 6K 没有内置水印图, 不打分辨率角标. `stereo_format` 只存用户手动值 (`NONE` 为明确设为非立体), 自动猜测不落库, 用 `effective_stereo_format` 推导. 整理时 `FileInfo.definition` 一律换成库内有效值. `cd` 仅用于整理配对. `mosaic` 只写入文件名与目录整段词表命中的马赛克标记 (无码 / 破解 / 流出); 同一次解析命中多个标记时取破解, 其次流出, 再次无码. 中字只有一个来源: 视频同目录的**关联字幕**存在且正文判为中文; 文件名里的「中字」「-C」「-UC」等不产生中字 (番号、版本、马赛克解析照旧). 存三列 (`MediaFile`): `has_external_subtitle` 是第一层事实, 只说同目录有库 `subtitle_extensions` 命中的关联字幕文件 (不看语言); `chinese_subtitle` 是判定结果 (可空, NULL 为还没判定), `subtitle_judgement` 是判定依据 (JSON). 生效值是 `MediaFile.has_subtitle` = `coalesce(chinese_subtitle, has_external_subtitle)`: 未判定的行沿用事实列, 因此迁移不动存量; SQL 侧必须用 `db/models.py::has_subtitle_predicate`, 两处口径一致. 封面角标、`{sub?}`、NFO 标签、更新文件标记、列表筛选、整理都传这个生效值给 `parse_file_info(has_subtitle=...)`, 不直接读 `has_external_subtitle`. 关联口径见 `parsing/file_info.py::SubtitleIndex`, 同目录其它影片的字幕不算命中, 目录读取不到时按无字幕处理. 判定在 `library/subtitle_judgement.py`: 逐份只读正文前 `SUBTITLE_READ_LIMIT_BYTES` 字节, 语言规则在 `parsing/subtitle_language.py` (编码认 UTF-8 / UTF-16 / GB18030 / Big5 / Shift-JIS (cp932; 假名够多时优先于 GB18030 / Big5, 两者都解不开时再试), UTF-8 坏字节占比不超过 `UTF8_BAD_RATIO_TOLERATED` 仍按 UTF-8; 去掉时间轴、序号与样式 (ASS 的 `\N` 按换行) 后判中文要两层都满足: 字符层有中文 (中文特有字 `ZH_ONLY_CHARS` 至少 `MIN_ZH_ONLY_DISTINCT` 种, 不含個・給・没・還 等日文也常用的字; 汉字数不少于 `MIN_HAN_FOR_ZH_ONLY` 时特有字占汉字比不低于 `ZH_ONLY_RATIO_CHINESE`, 否则汉字占文字比不低于 `HAN_RATIO_CHINESE`), 行层中文是对白主体 (「中文行」= 含汉字不含假名或含特有字的行, 占含汉字 / 假名的对白行不低于 `ZH_LINE_SHARE_CHINESE`; 只看字符层时日文字幕夹两行中文歌词就能凑够特有字). 两层都满足判中文, 优先于假名比, 中日双语 (含短的) 因此判中文; 否则假名比高判日文, 其余判其它; 读不出的不打标签). `subtitle_judgement` 记 `judged_at`、`code_version`、`rule_version` (`SUBTITLE_RULE_VERSION`, 改规则或阈值时手动加一; `subtitle_rule_fingerprint()` 把阈值、字集与编码顺序算成哈希, `tests/parsing/test_subtitle_language.py::RULE_FINGERPRINTS` 按版本登记, 改了判据不加版本测试会失败)、每份字幕一条 (`path` / `size` / `mtime_ns` / `verdict` / `encoding` / `han_ratio` / `kana_ratio` / `zh_only_ratio` / `zh_line_share` / `letters` / `reason`) 与汇总 `outcome` (`chinese` / `japanese` / `other` / `unreadable` / `none` / `disabled`) 和 `chinese`; 库关闭字幕发现记 `disabled`、没有字幕记 `none`、全部读不出记 `unreadable`, 判定列都写 False. 记录经 `GET /media` 的 `subtitle_judgement` 可查. 写入点: `handlers/_common.py::register_media_file`、库扫描 (`handlers/refresh.py::_sync_media_file`)、`refresh_external_subtitle` (更新文件标记、整理落盘后、修改 path). 缓存键是字幕文件集合加每个文件的 `size` 与 `mtime_ns` 加 `rule_version` (不含 `code_version`): 都没变时沿用旧记录, 不读文件也不写库; 扫描的字幕来自遍历已建好的索引 (`LibraryHit.subtitles`), 不再对每个视频列目录. 只删除字幕不会触发复查, 视频重新登记、更换 path 或所在库被扫描时才回退.

Metadata 列表与 `/media` 文件行的角标与筛选: 有码 / 无码取条目类型 (没有挂载文件也成立), 无码再并上「存在无码标记的文件」; 中字 / 分辨率 / 破解 / 流出按关联 EXISTS 或页级聚合 (`file_phase`) 判定, 任一挂载文件具备即亮, `definition` 取最高档; 布尔取值的口径见 [api.md](api.md). 文件行同样返回派生的 `censored` / `uncensored`: `censored` 取这一份文件的性质 (带无码标记的副本不算有码), `uncensored` 与列表筛选同口径, 未绑定条目的文件只看自身标记. VR 标识与 `GET /metadata` 的 `vr` 筛选不来自文件相位, 也不物化: 只依据 `Metadata.tags` 与 `parsing/file_info.py::VR_TAGS` 的整体相等判定, 番号不参与; Python 与 SQL 两侧共用同一份词表 (`db/models.py::metadata_vr_predicate`, 用法同 `has_subtitle_predicate`), 因此重命名 / 合并标签后判定立即变化, 无需回填. 代价是判定随 `tags` 的单源取值: 字段链首个非空站点不给 VR 标签的条目判为否.

马赛克性质 (`parsing/file_info.py::MosaicNature`) 是**展示口径**, 不落库: 词表标记优先, 没命中时继承条目类型的有码 / 无码 (HEYZO 等无标记的无码番因此也显示无码), 其余类型为空. 模板占位符 `{mosaic?}` 输出它 (`{content_type}` 输出条目类型), 因此 `censored=` 是合法映射键; 筛选参数与列仍只有标记三个取值.

## Library 归属

与 Emby Library 概念对齐: 一个 Library = 一个根目录 + 一组路径模板 + 整理方式 (`move_mode`) + 自动化级别 (`automation`: none / watch / scrape) + 发现通道 (`ingest`: native / clouddrive) + 跳过规则. `automation` 只控制发现侧 (不监控 / 仅登记 / 登记后自动刮削); `ingest=clouddrive` 必填 `cloud_path` 且不挂 watchdog Observer, 契约见 [watcher.md](watcher.md). **自动整理**由库级 `auto_organize` (默认关闭, 与 `automation` 正交) 决定, 触发与次序见 [task-system.md](task-system.md); 关闭时落盘只由手动 ORGANIZE 执行. **库路径在写入时解析为真实路径**, 但值没变就不改写形式: 老库的库根可能还没解析, 而索引行与它同一写法. 索引路径、模板产物与任务范围一律按字面路径比较, 别名与真实路径混用会把同一个文件算成两条索引 — 任务范围仅在该库路径已是真实路径时才跟着规范化.

**每个 `MediaFile` 必须持久关联到唯一 Library** (`MediaFile.library_id` 非空 FK). 归属在文件**入库时确定**, 此后只有 ORGANIZE 整理到去向库会改它 (见 [task-system.md](task-system.md) 整理去向), 入口行为一致: watcher 按监控根绑定的 `library_id`, scan 按 payload 自带, 手动 by-number scrape / RSS 发现与文件无关因而无归属. 库目录落盘只由 ORGANIZE 执行 — 读 `media_file.library_id` 取模板与整理方式, 是归属的唯一真值来源; SCRAPE 用 `media_file_id` 只作查询输入与回写关联, 不移动文件.

一库一根目录, 目录不重叠由用户保证 (不强制校验); 不提供一库多目录, 多根须另建子表.

## 多源字段保留策略

| 字段类型 | 存储方式 | 取舍 |
|----------|---------|----------|
| 单源字段 (`title`, `studio`, `plot`, ...) | 沿链取首个非空值; 列表型 (标签 / 导演) 整份列表取首个非空; 演员见 `aggregate/engine.py::_merge_actor_lists`: 首个非空来源为主选 (javlibrary 每部最多只列 10 人, 恰为 10 人时不单独定名单), 链上别的来源完整包含它且人更多时改用该来源, 互不包含时不在名单里的人要出现在至少两个独立站点才补入, 男优不因此补入; **只留女演员 (用户 2026-12-16 定, 与 NFO 一致)**: 合成之后 (`actor_merge.drop_male_actors`, 由 `_resolve_actors` 调用, 旧 NFO 并集也经过它) 把男演员从名单剔除 —— 自己标了男、任一来源 (含旧 NFO 快照) 里同一个人标了男、或演员库里这个人的实体性别是男 (`_Genders` 口径); 性别未知的保留; 剔除的人记进 `field_notes['actors']` (`male_removed:名字、…`); 男演员实体本身不删, 之后成孤儿由孤儿清理按规则处理 (有资料的受保护). 名单只有男演员 (剔除会变空) 时原样保留并记 `field_notes['actors'] = only_male_actors` 留给人工; 性别只来自影片出演名单、没有演员资料站证实的演员, `field_sources['gender']` 记 `film_cast` (值不变; 存量 field_sources.gender 为空的同样按「未证实」看, 不迁移). 存量 (已关联男演员的影片) 用 `parts=["metadata"]` 的重刮、只用库里快照重新合并 (`use_cache` 含 `metadata`, 不联网); 同一人按名字写法与演员库别名表判断 | 覆盖大多数场景 | 覆盖大多数场景 |
| 聚合类 URL (`poster_urls`, `thumb_urls`, ...) | list, 按字段站点顺序拼接各站非空值 (相同 URL 保留首次), 物化后成功者前置 (见 [task-system.md](task-system.md)) | 下载时顺序尝试, 某站失效不需重新刮削 |
| `extrafanart_urls` / `scores` | `dict[site, …]` 按站点分组; **首项即取值** (剧照集与单值评分都取第一个站点) | 集合与量表都站点特异. 顺序参与真值: 剧照的键序变化必须落库并通知下游; 评分的键序变化只需落库. `scores` 是归一后的十分制, 原分与来源满分只存在 `raw` 快照里 |
| `rating` | 综合评分, 派生列; 不是真值, 不进 `MetadataFields` | 由 `aggregate/rating.py::compute_rating` 按 `scores`、`raw` 中各站 `score_count` 与锁定集合派生: 评分被锁定或 `rating.mode = priority` 时取 `scores` 首值, 否则人数加权并做贝叶斯修正. 写入时重算: `upsert_metadata` / `update_metadata` 写完列后计算; `merge_metadata_entries` 不重算. 全库重算 `recompute_ratings` 分批各取一次写锁, 只写变化的行, 不改 `updated_at`, 触发时机为进程启动与热配置 `rating` 段变化. 排序、NFO `<rating>` 与 API `score` 读生效分 (见下一行), 综合评分为空时回退 `scores` 首值 |
| `user_rating` | 个人评分 (0–10), 不是真值, 不纳入字段锁 | 只由用户经 `update_metadata(mode=MANUAL)` 写入与清空 (`None`), 越界抛 `check_user_rating` 的 `ValueError`; 刮削 / 聚合 / `recompute_ratings` 不触及, AUTO 写入会丢弃它. 生效分 `Metadata.score` = `user_rating` → `rating` → `scores` 首值, 按评分排序键为 `coalesce(user_rating, rating)`. `merge_metadata_entries` 在目标为空时取第一个有值的来源 |
| `raw` | `{site: {field: value}}` 原始快照 | 支持离线重新聚合与站点级复用 (见 [task-system.md](task-system.md)) |

长文本 (`plot` / 演员 `overview`) 存**纯文本**: 上游的 HTML 片段、HTML 实体、异体空白 (NBSP / 全角空格)、XML 非法字符在入库前归一, HTML 换行与段落变成 `\n` 与空行. 归一必须幂等, 只在聚合输出与落库写入两处发生 (见 `utils/text.py`), 因此 `raw` 快照、merge 输入与库内值是同一份规范文本; 消费端 (NFO 写出、前端) 不识别 HTML. 存量行在下次写入时被清理.

`title` 开头的本片番号 (大小写、连字符、空格、0 填充的差异都算) 在同一入口 (`aggregate/engine.py::_normalize_source_text`, `utils/text.py::strip_number_prefix`) 对所有来源统一剥掉, 爬虫不各自处理; 它是确定性规则, 第一层快照里的标题因此也不带番号前缀. 标题里的促销标记按设置 `scraping.title_noise_patterns` (正则词表, 默认覆盖 4K 映像宣传、`（BOD）`、MGS 特典映像与配信 / 特典宣传括号) 整段去掉, 只在取值时做 (`aggregate/engine.py::_fill_scalar`, 词表经 `title_noise_patterns` 带入), 第一层快照与 `raw` 存来源原文, 改词表不让快照变; 清完为空则不动.

### `field_sources`

`{field_name: site_name}`, 仅记录**单源字段**的来源; 多源字段自带来源结构, 不写入. 只有非空取值才记来源, 因此为空不代表刮削失败 (判据见 [task-system.md](task-system.md)). 手动写入 (`WriteMode.MANUAL`: 编辑接口、助理、人工审核、合并对话框选定的来源值; 合并带的来源名被 `manual` 覆盖) 的字段记 `manual` (`MANUAL_FIELD_SOURCE`), 旧 NFO 导入的锁解开判定据此认出人工改动; 字段解锁后的自动写入改回站点. 用途是调试多源不一致与前端展示来源, 除此之外不参与业务逻辑; 未锁定字段重新刮削后被覆盖, 锁定字段保留原来源 (见「字段锁定」).

`raw` 里本次任务实际请求过的兜底来源 (第三段) 的快照多一个内部键 `_rescue: true` (`aggregate.rescue.RESCUE_MARK`), 是上述一致要求的唯一例外: 它不是 `MediaMetadata` 字段 (反序列化时被忽略), 只用来让证据过滤、旧 NFO 比对与审核重试认出兜底快照 (含插件站), 不要当数据读.

**站点这次没取到不删旧快照** (数据三层: 外部原始数据是第一层): 刮削保存 `raw` 一律按站点合并 (`upsert_metadata(merge_raw=True, stale=StalePlan)`, 与 `use_cache` 无关): 本次真正联网取到的站整份取代旧快照; 缓存命中的站库里旧快照整份保留 (含内部键); 其余没取到的站旧快照保留, 并多一个内部键 `_stale: {at, reason, http_status?, detail?}` (`aggregate/stale.py`; 同 `_rescue`, 不是 `MediaMetadata` 字段, 反序列化忽略). `reason` 取失败原因 (`FailureReason`: login_required / timeout / not_found / cloudflare_* …) 或 `skipped_by_prefix` / `not_in_route` (路由里删掉了) / `not_fetched` / `ambiguous` (同号多条目分不清是哪一部, 没查网上站) / `clue_mismatch` (结果与年份 / 片商 / 演员线索对不上). 任务结果 (`ScrapeResult` / `ActorScrapeResult`) 的 `stale_sites` 列出本次标上的快照键. 下次该站取到时新快照取代旧的, 标记随之消失. **站级身份核对排除 / 定不下的站也不删旧快照**: 快照留在 `raw` 并打内部键 `_identity: {state: excluded|held, at, …}` (`aggregate/stale.py::identity_mark`; 排除的站聚合时放进 `AggregateResult.identity_raw`, handler 落库时合回 `raw`; `upsert_metadata(drop_raw_sites=…)` 参数保留但刮削不再用). 数据三层第 0 期 (PR 124, 含 W3「覆盖、删除前先归档」) 合入后, 覆盖路径先归档再覆盖即可, 与本标记不冲突. **读库当证据的地方一律经 `current_sources(raw)` 滤掉带 `_stale` 与 `_identity` 的快照** (旧 NFO 窄化重聚合投票例外, 用 `vote_sources` 只滤 `_stale`: 被排除 / 定不下的站正是「不一致」的那一票) (旧 NFO 比对 / 审核重试、完整性「来源没有」、分类与标签来源统计、标签译名、综合评分人数、系列文件夹审核、演员作品比对、系列 ID 补全); 详情接口原样返回 `raw`, 前端合并对话框把带 `_stale` 的来源标「旧数据」. 缓存复用时按 `aggregate/stale.py::retry_decision` 区分 (`_fetch_one` / 演员 `_fetch_site`): `ambiguous` / `clue_mismatch` 的旧快照可能属于另一部片, **不当缓存复用**, 重新请求, 再失败也保留原因 (本次失败另记在 `_stale.last_failure`) 且**永不作为回退快照进聚合**; 失败类原因 (`login_required` / `timeout` 等) 按原因**冷却重试**: 自 `_stale.tried_at` (只在真的发出请求时写) 起, 登录墙、Cloudflare 拦截、IP 被封、地区限制、年龄验证与解析错误 24 小时、查无此片 (`not_found` / `no_usable_metadata`) 7 天、超时与网络错误及其它失败原因 1 小时 (常量 `RETRY_COOLDOWN` / `DEFAULT_COOLDOWN`), 冷却期内缓存模式照常复用旧快照、不请求, 只更新 `_stale.at`; 冷却已过 (或旧标记没有 `tried_at`) 先重新请求一次, 成功就取代并清掉标记, 仍失败则退回用旧快照: 内容保留, `_stale` 换成本次的失败原因与时间, 进 `stale_sites` 与 `stale_fallback_sites`; 非失败类原因 (没查 / 不在路由 / 前缀跳过) 的站点回到路由里时同样先重试一次, 成功即清掉标记, 不会一直挂着. 线索判定先于「缓存命中」: 缓存模式下线索对不上的快照同样标 `clue_mismatch`. **综合评分人数取自全部快照** (含带 `_stale` 的): 退回使用的旧快照进了聚合 (`scores` 里有它), 人数必须来自同一份快照. `local_nfo` 不是网站, 不按路由判没查: 只有这次确实去读了旧 NFO 却没读到才标 `nfo_not_found`, 不带文件的刮削保持它原样. **缓存命中的快照写回方式**: 以库里旧快照为底、本次聚合产出的副本逐键叠上去 (`{**旧, **新}`) — 旧快照的内容与 `_stale` / `_restored_from` / `_rescue` 等内部键保留 (副本经 `model_dump` 抹掉了它们), 本次对快照的有意修改 (如演员的 `identity_unchecked`) 仍生效; 选叠加而不是「只补内部键」, 因为归一化与有意修改都出在副本的同名键上. 已知限制: 以后从 `MediaMetadata` / `ActorMetadata` 删掉字段时, 叠加会把旧快照里的该字段原样留着 (副本不再带这个键, 没有东西把它覆盖掉); 删字段的迁移需要自己清 `raw` 里的旧键. 演员 `Actor.raw` 读库位置按证据处理: 身份核对用的已存快照 (`_stored_snapshots`)、性别证据 (`facets`)、艺名核对的新旧判断都经 `current_sources`; 「是否刮过」(`is_actor_scraped`、只有 sougouwiki 的判断) 与简介来源 (`actor_overview.overview_source`, 说明当前简介的出处, 不是证据) 不过滤. 演员 `Actor.raw` 同样处理 (`merge_actor_scrape_result` 保留旧快照, 缓存命中的原样不动, 没取到的标 `_stale`). 从备份找回已丢的快照: `scripts/restore_raw_from_backup.py` (默认空跑; 经 `Repository.add_raw_snapshots` 一个写事务只合并 `raw` 一列, 不重算评分、不刷新 `updated_at`; 放回的快照记 `_restored_from`; 有排队 / 运行中的刮削任务时拒绝).

`raw` 的字段名 / 类型必须与当前 `MediaMetadata` 一致 — 站点级复用会把它直接反序列化. 模型改名或改类型时, 结果列与 raw 是两份数据, 需单独的 data migration (见 [database.md](database.md) Autogenerate 盲区).

## 字段锁定

`Metadata.locked_fields` / `Actor.locked_fields` 是字段级锁集合 (取值 `MetadataField` / `ActorField`, 空集为未锁定); 没有条目级开关, 「全部锁定」由前端写入全集. 可锁集合即各枚举全集; 身份、来源映射与刮削缓存字段不可锁 — 冻结后重刮与手动 merge 都失效. 别名可锁, 但真值在 `actor_aliases` 行: 锁判定落在该行的自动写入点, 不进值对象的锁定回填.

写入策略由 `WriteMode` 表达, repository 默认 `AUTO` (自动写入者漏传策略时只会未加锁, 不会误加锁; 手动调用点显式传 `MANUAL`):

- `AUTO`: 跳过锁定列并保留其既有值与既有 `field_sources`; `raw` 始终更新, 只更新 `raw` 也刷新 `updated_at`, 因此全锁条目仍参与 RESCRAPE 的年龄选择. 写入位置: 影片 `upsert_metadata` (`ScrapeHandler`); 演员 `save_actor` (ACTOR_SCRAPE) 与 `clean_actor_names` 的 `Actor.gender` 填空与别名行写入.
- `MANUAL`: 无视锁, 并把本次写入的可锁字段并入 `locked_fields`. 写入位置: 两端 REST PATCH / merge / crop 与 Agent 工具.
- `set_metadata_locks` / `set_actor_locks` 整体替换锁集合; 锁集合本身的变更不刷新 `updated_at`.
- **用户锁的记录** (`Metadata.user_locked_fields`, 只有影片有): 哪些锁是用户加的. `set_metadata_locks` (REST `PUT /locks`、助理工具; 程序自己调时传 `by_user=False`; 先取写锁) 相对现有锁新增的字段与 `mark_user` 点名的字段 (详情页「全部锁定」, 已锁的也记)、`MANUAL` 写入随之加的锁、详情页选来源时保持锁定的字段并入; 锁被去掉 (含程序解锁) 时一并去掉; 程序按判定改值 (`settle_nfo_review`) 不加锁也不改这一列. 重导与带旧 NFO 的刮削据此解开没有用户证据的锁 (证据: 这一列、`field_sources` 记 `manual`、`MANUAL` 判定行, 口径 `repo_types.user_evidence_fields`, 见 [llm.md](llm.md)); 所有会改值或解锁的程序路径 (刮削写库事务里的二次核对、`_release_stale_locks`、审核页重试 `settle_nfo_review`) 都先看这份证据, 有证据的锁不解开也不改值. 迁移前的锁没有记录, 不回填. 统一写法不算改值 (用户 12-12 定): 片商 / 厂牌显示名同步 (`FACET_NAMES_SYNC`, 含逐片结论)、按分类规则把别名并到同一个名字、合并重复标签 (`set_film_tags`) 照样作用于用户锁住的字段, 锁本身不动.
- 演员 `clear_actor_person` (REST `POST /actors/batch` 的 `clear_person` 动作) 清空档案 + `field_sources` + 锁 + `raw`, 保留 `name` / `gender`: 旧快照留着会在下次刮削被原样写回; 而 `raw` 非空是链式自动刮削的跳过判据, 清空后该演员重新入队, 代价是下次刮削全站重取.
- 分类治理与实体 rename / delete 不读锁, 也不自动上锁 (用户显式操作); 演员实体 merge 例外: 源锁集并入 target, 而填空并入的未锁字段不额外上锁.

## 可写字段与 req↔repo 兼容性

更新一条记录时存在三个模型, 字段集呈包含关系: **req model (对外) ⊆ repo 入参 TypedDict (对内) ⊆ DB 列**.

- **DB 列**: ground truth, 全部可持久化字段.
- **repo 入参 TypedDict** (`src/amane/db/repo_types.py`): repo update 方法接受的内部可写字段. 比 DB 列窄 (排除主键 / 时间戳), 但比外部可写字段宽 — 含仅后端可写字段 (`Metadata.raw` / `field_sources` 由刮削写入, `Schedule.next_run` / `last_run` 由调度器维护).
- **req model** (`src/amane/api/models/`): 对外可写字段. 多数经 `create_partial_model(DBModel, ignore_fields=...)` 从 DB 模型派生, 个别需字段约束 (长度上限等) 时显式声明. `ignore_fields` 把只读列与仅后端可写字段从模型上**彻底移除**, 阻断外部经 API 越权赋值; 非 DB 列的可写字段 (如 `Actor.aliases` 别名行) 经 `extra_fields` 显式纳入, 同样 partial 化且显式 `null` 被拒.

**可写字段约束** (无运行时反射):

1. repo update 方法**显式逐字段赋值**, 不用 `setattr`; 字段名与类型兼容性由静态类型检查保证, TypedDict 与 DB 列漂移会直接编译期报错.
2. 派生 req 的 req↔DB 字段 / 类型兼容性由 `create_partial_model` 的构造保证, 只需验证该函数正确; 显式声明的 req (`StringConstraints` 等约束无法经派生保留) 与手写响应模型一样登记进 `tests/api/test_schema_repo_compat.py` 的字段纪律表 — 字段名 ⊆ repo TypedDict ⊆ DB 列, 只读字段不得出现. 手写且必须是某表列字段子集的响应模型用 `@subset_of(..., covariant=)` 在导入时校验.
3. 端点把窄的 req `model_dump` 结果传入宽的 repo 方法; 唯一运行时缝隙 (req 键须 ⊆ TypedDict 键, 否则多余键被 repo 静默丢弃) 由字段纪律测试兜底.

PATCH 三态: **省略键** = 不更新 (`exclude_unset`); **显式值** = 写入; **显式 `null`** 仅当源列本就可空时表示清空. 源列非 Optional 时显式 `null` 一律 422 — 派生模型由 `create_partial_model` 拒绝, 显式声明的模型自行校验. 空 glob 的合法写入是 `[]`.

`create_partial_model` 的 `ignore_fields` 依赖「生成模型不继承源字段」才能真正移除字段, 因此仅对 `table=True` 的 SQLModel 有效; 对普通 `BaseModel` 传 `ignore_fields` 会显式报错, 以免被忽略字段经继承泄漏.

## 删除级联

| 操作 | 级联行为 | 后果 |
|------|---------|------|
| `MediaFile` 删除 | 不级联 Metadata | Metadata 是一等公民; 文件索引消失不影响元数据条目 |
| `Metadata` 删除 | **nullify** `MediaFile.metadata_id`, 状态回 `PENDING` | 应用层级联 (`delete_metadata`); 文件本身保留, 可再刮削 |
| `Metadata` 删除 / 合并掉来源条目 | **级联删除** `scrape_provenance`、`unmask_records`、`unmask_decisions` 与 `costar_records` 行 | 数据库外键 `ON DELETE CASCADE` (引擎启用 `PRAGMA foreign_keys`); 合并后目标条目保留自己的来历 |
| `Metadata` 合并 | 来源的 `MediaFile` / `Comment` / `MetadataUserTag` 改挂 target 并去重, 分类投影与来源条目删除 | `merge_metadata_entries`; target 字段与锁定不变, `raw` 只补目标缺失的站点 (来源之间按传入顺序), 不重新聚合; 请求的 `rescrape` 在合并提交后对目标番号入队 SCRAPE (复用 raw 缓存), 由聚合按当前优先级重建字段与站点级字典 |
| 弃置 | `Metadata.discarded_at` (带索引) 与 `discard` (JSON, 形状见 `db/discard.py::DiscardRecord`: 原因、评价、每个视频的压缩包与成员) 一并写入, 同一事务删除已移走视频的 `MediaFile` 行 | 元数据与图片保留; 清除状态即还原. 已弃置条目不能合并 (`merge_metadata_entries` 抛 `ValueError`). 见 [task-system.md](task-system.md) 弃置 |
| `Library` 删除 | **级联删除** `MediaFile` | 应用层级联 (`delete_library` 先 flush 删子表再删库, 无 ORM relationship). 仅删 DB 索引, 不动磁盘文件; 路由层同时 `remove_library` 停止监控 |
| `Feed` 删除 | **级联删除** `FeedItem` | 应用层级联; 已入队的 SCRAPE / Metadata 不受影响 |
| `UserTag` 删除 | **级联删除**两张关联表的挂载行 | 应用层级联 (不依赖 FK pragma); 合并用户标签时源标签的挂载先迁入 target 再删实体 |
| `Actor` 删除 / 合并 | 删除其标签挂载行; 合并时源演员的挂载并入 target | 应用层级联, 与别名行同处处理 |
| `Resource` 清理 | CLEANUP 回收未引用 | 扫描全部 Metadata 媒体 URL 字段与 `Actor.image_urls`, 删不被引用的 Resource (文件 + 行). 非 LRU |
| 文件 move / hardlink 后 | 路径仍在去向库 (默认本库) 内则 ORGANIZE 更新 `MediaFile.path` (去向库不同则连同 `library_id`); 已不在去向库内且源路径不在磁盘上则删除该行 | 外部直接挪文件不触发更新, 由 watcher 检测. 见 [task-system.md](task-system.md) 落盘执行 |

## Library 整理布局

每个 Library 持有 `move_mode` (move / copy / hardlink / symlink)、一组按资源类型独立的路径模板与整理默认 (`write_nfo` / `copy_resources`), 因此同一进程里各库可以不同; 剧照另有一个文件名模板. `copy_resources` 与刮削热配置 `scraping.download_resources` 共用 `DownloadableResource` 枚举但互不读写 — 前者控制复制到库路径, 后者控制写入 Resource 目录. ORGANIZE payload 上对应字段为 `None` 时在执行时取去向库设置 (提交时不快照), 非空则对该次任务全部文件生效.

整理去向 (`series_kind` / `organize_target_id` / `misfit_target_id`): 目标是库 id, 无外键, 删库时应用层置空. 放错库只看条目 `metadata.series` (去空白后非空为系列片), 规则见 `organize/misfit.py`, 组合约束见 `db/repos/libraries.py::_validate_organize_targets`. 单集库的任一模板不得引用 `{series}` (无系列时渲染为 Unknown), 保存时按合并后的最终状态拒绝, 判定见 `organize/path_templates.py::single_library_series_template_error`. 设了去向的库必须用移动: 复制 / 链接会让同一文件在两个库各留一行, 本功能不支持. 写入请求另可只写 `*_target_path` (与 id 互斥; 空串 / null 清空): 文件夹正好是某库的根就复用, 否则同一写事务里按本库配置新建去向库 (只整理、不监控、模板按布局改写, 规则见 `organize/target_library.py`), 目录在其余校验通过后经 `library/fsops.py` 创建, 响应回显去向库的根目录.

`trailer_pattern` 只在库上: 对**文件名 (含扩展名)** 做正则搜索, 命中则 REFRESH 扫描与 watcher 都不把该文件当正片入库; 空串关闭. `min_file_size` (字节, 默认 0 关闭) 只过滤**扫描视频**: 只比较白名单内视频的磁盘大小, 与登记共用 `library/rules.py::media_file_size`, 不读库内快照. 低于阈值与文件黑名单同语义: REFRESH / watcher 不入库, 整库扫描列为清理候选.

`blacklist_patterns` (正则列表) 与预告片同属「文件名匹配即跳过」, 差别在处置:

- 命中文件与低于阈值的视频是**无效文件**, 由整库扫描 (REFRESH 或 SCAN_INVALID) 列进清理清单, 用户确认后由 DELETE 删除; 未纳入索引或不匹配 glob 的文件同样进清单, 扫描不看索引.
- 预告片只跳过不动 — 它是模板产物, 属于库内容.
- 清理只碰清单里的条目: 清单记录生成时的库根, DELETE 执行前比对, 不一致即失败. 删除后索引按路径 (目录按前缀) 清理, 不释放 Resource — 资源留在 Resource 目录直到该 Metadata 被删除后由 CLEANUP 回收.
- `.amane_undo` 是测试模式的撤回存放处, 与 `.amane_trash` 同等被扫描 / 监控 / 整理 / 清理 / 删除忽略, 但不属于旧图片回收站 (后者只管 `.amane_trash`); 见 [task-system.md](task-system.md) 测试模式.
- `.amane_trash` 是库内回收目录 (媒体库常在网络盘上, 系统回收站不可用): 目录本身与任意深度下级路径在任何扫描 / 监控中都恒被忽略, 手动移出则被当作新文件重新入库. 删除 (清单删除、零散的 `fsops.remove`) 也先同卷改名挪进这里 (批次类型 `delete`, 写入见 `src/amane/library/recycle.py`, 契约见 [task-system.md](task-system.md) 清理清单), 媒体服务器需自行排除该目录 (见用户文档「对接 Emby / Jellyfin」). 整理在 `scraping.keep_existing_images` 关闭时、「更新文件标记」(`handlers/file_marks.py`, 只替换已存在的 poster / thumb, 强制替换, 不看该开关) 在替换时, 把被替换的旧图片挪入 `.amane_trash/<批次>/<相对库根的路径>`, 批次 = 一次任务, 带清单 `.amane-batch.json` (读写见 `src/amane/library/trash.py`); 库外目标 (链接树) 的旧文件挪入其所在目录旁的 `.amane_trash`, 不在库根回收目录内, 因而不可经界面还原. 「更新文件标记」按视频当前位置渲染附属模板 (`organize/path_templates.py::resolve_companion_paths`) 定位图片与已关联影片的 NFO, 不重算视频模板, 设了 `link_template` 的库跳过图片与 NFO; 模板路径上的 NFO 不存在 (含未关联影片) 时 NFO 退回视频旁查找 (`nfo_marks._locate_nfo`): 同名优先, 仅在目录只有这一个视频时才认非同名 NFO, 否则 AMBIGUOUS. 带清单的批次由「旧图片回收站」列出与还原, 无清单的历史内容与残留由清理面板处置.
- 清除整理后留在源目录的旧文件 (`legacy_cleanup.*` 默认全关, 只由用户在界面确认或打开 `after_organize` 触发): 整理提交时写一行 `OrganizeHistory` (源路径来源, 只追加, 无外键), 判定在 `organize/legacy_cleanup.py::plan_film`, 编排在 `handlers/legacy_cleanup.py` (预览存进程内存 `LegacyCleanupStore`, 任务只能作用于预览的子集, 同库与整理共用 `LibraryTaskLocks`). 旧文件挪进源库 `.amane_trash` (批次类型 `legacy_cleanup`, 经旧图片回收站还原), 旧 NFO 先按内容哈希留底到 `{data_dir}/legacy_files/` 再挪; 任何一部片当前成品路径、视频、字幕、整理时刻之后修改的文件永不清除.
- 跳过正则在扫描 / 监控侧**逐条编译、任一命中即跳过**; 不允许用 `|` 拼接 (用户全局旗标拼在联合式中间会触发 re 的 "global flags not at the start"). 空列表关闭.

分集 (CD) 检测只做在 ORGANIZE 时, 不落库, 写回靠路径模板里的 `{cd?}`. 文件名无分集时, 直接父目录整段为 `CDn` / `PARTn` 也可认. **幂等**: 写出的分集 / 马赛克 / 分辨率格式须能被同一检测逻辑反推 (中字落在随视频改名的外挂字幕上, 不靠文件名), 否则二次整理会丢失标记 — 当前只文档约束, 不加验证.

字幕: ORGANIZE 在视频**挪走前**扫描其同目录 (不递归、不入库、不扫描同目录其它视频), 扩展名由库 `subtitle_extensions` 配置; 多个字幕全部搬走不挑主字幕, 放置采用与视频相同的 `move_mode`. 配对与中字判定同源 (`parsing/file_info.py::has_subtitle_in_dir`): 番号对得上, 或番号解析不出时主名相同, 两者都要求分集对得上. 字幕只解析**文件名** (`text=` 入参), 否则 `chs.srt` 会被当成番号. 中字落盘 (`{sub?}` 与封面角标) 直接取生效值 `MediaFile.has_subtitle` (只认判为中文的字幕, 日文字幕随视频搬走但不带 -C), 不重扫目录.

系列文件夹校验 (规则与处理见 `handlers/series_folder.py`): 拦截点在 `handlers/file.py` 的 `apply_file_operations` 之前, 被拦下的文件不落盘不改库, 并写入 `series_folder_reviews` 表. 人工放行后入队 ORGANIZE, 不看库的 `auto_organize`. `accept_new` 只对批准时 `folder_name_for` 的值有效, 它再变就重新拦下.

重复影片检查 (版本规则只在 `organize/duplicates.py::are_duplicates`, 拦截与候选见 `handlers/duplicates.py`): 同条目、分段相容、版本相同 (或版本不同但内容明显不同) 的文件互为重复, 候选范围是所有媒体库, 中字与分辨率不区分版本. 内容比对 (`organize/duplicates.py::compare_content`, NFO 摘要与文件时长): 演员无交集, 或年份 / 时长 / 片商至少 `IDENTITY_MIN_CONFLICTING_ITEMS` 项不符即明显不同, 标题只展示; 规范化与项数门槛复用 `aggregate/reconcile.py`, 与视频身份同口径. 列表接口一并给出各文件的 NFO 摘要与不符的项; 「两部都是真的」(`different_films`) 把被拦下的文件绑到同号的兄弟条目 (旧 NFO 年份与其 variant 或发行年份相符的, 没有就新建一个空条目) 并为两个文件入队重新刮削 (不读旧 raw 快照), 记 `DIFFERENT_FILMS`, 被拦下的文件的整理由刮削成功后的自动整理接上. 版本分普通 / 无码 / 破解 / 流出, 取第一个命中的: 视频旁 NFO 与 `.nfo.bak` 的 `<tag>` / `<genre>` (含流出、破解、无码, 多个命中取 流出 > 破解 > 无码; 以「片商:」「发行商:」开头的项不算), 文件自己的标记 (`MediaFile.mosaic`, 与水印同源), 无码条目类型, 都没有为普通版 (有码与类型未知同版本). 拦截点在系列文件夹校验之前, 受 `nfo.duplicate_check` 控制, 被拦下的文件不落盘不改库, 写入 `duplicate_reviews` 表; 候选自己处于待确认时不算, 因此同一批的两个新文件只拦一个. 人工的决定: `replace` / `keep_old` 把落选一份的视频移入其库根的 `.amane_trash` (批次类型 `duplicate`, 无界面还原) 并删除文件行; 视频所在目录是番号文件夹 (名字以番号开头, 其中无别的视频、库里无别的文件行落在其下, 且不是库根) 时整个文件夹一并移入, 因此变空的父目录随之删除, 否则只移入视频与外挂字幕 (`handlers/duplicates.py::trash_media_file`), `keep_both` 记下批准时的候选集合, 此后只要候选仍在其内即放行, 出现新的重复就重新拦下. 两个文件外键均为 `SET NULL`, 路径快照列保证记录在文件行删除后仍可显示. 只扫描的库 (自己没配整理去向与纠错去向, 也不自动整理; 去向库算, 去向都为空时库也可以原地整理, 此时整理阶段的查重照常生效) 不经整理阶段, 扫描结束与启动时由 `handlers/scan_duplicates.py::refresh_scan_only_alerts` 按同一规则 (`are_duplicates(unbound_by_number=True)`: 文件多半没刮削, 未绑定的按文件名解析的番号比) 找同番号文件, 按库登记一条系统告警 (内容不变不重复登记也不重复写日志, 没有重复了或库删除后清掉; 告警栏在进程内, 启动时补算). 先在内存里按番号分组, 只有成员 2 个及以上的组才读盘; 只读, 不搁置、不改库、不动文件, 配了去向的来源库不提醒. 告警暂无「忽略」入口.

身份待审 (`identity_reviews`, 差异行是 JSON, 不需要迁移): `difference_reasons` 取 `DifferenceReason`, 除旧 NFO 与网上差别很大的几种外还有 `source_conflict` (网上来源之间认成了不同的片, 由站级身份核对产生, 见 [task-system.md](task-system.md) 「字段级多源聚合」). 这类差异行 `nfo` 是主群取值、`online` 是存疑站取值 (存疑不排除), 另带 `site`; 刮削时与旧 NFO 的结论合并写入同一条待审.

`identity_reviews.verdict` 可空, `prior_findings` (JSON 列表, 可空) 记旧结论: 待审结案为「重新核对通过」(`RECHECKED`, 含片长审核 / 副本变动时撤回) 时, 本行的判定、把握、理由、片长、差别原因与差别按结案先后追加进 `prior_findings` (每条带 `settled_at`, ISO 带时区), 再清空本行对应列, 不让旧结论冒充现状; 没有旧结论 (`verdict` 为空) 的行不追加. 迁移 `c7a3e5b19d40` 把存量 `RECHECKED` 行的旧结论搬进来; 降级时最后一条写回本行, 更早的几条随列删除.

`link_template` 为空则不创建链接, 非空时 ORGANIZE 在视频就位后按该模板写一条指向真实视频的链接 (`link_mode=strm` 写 `.strm`, `symlink` 做符号链接). 链接必须在库外, 否则 REFRESH 会把链接再扫描为媒体. `.strm` 正文由库级 `strm_content_template` 决定 (空则写一行视频绝对路径); 模板引用 `{video_relpath}` 且整理后路径不在本库内时失败, 不写出错误正文. 默认附属模板用 `{link_dir}`, 因此填链接模板后 NFO / 海报自动跟随链接.

模板语言在 `organize/template.py`, 只约束以下几点: 占位符分相位注入 (`metadata` → file 相位 → `apply_video` → `apply_link`), file 相位未检出是**空串**不是 `Unknown`; `{index}` / `{index_padded}` 不在这些相位里, 只在剧照文件名模板的写盘渲染中有值 (补零宽度取本轮张数位数), 其它模板输出 `Unknown`, 因此剧照文件名由复制阶段渲染并依赖 `ResolvedPaths.context` 携带同一份取值, 不由 `resolve_paths` 产出; 渲染时把 `{title}` / `{actor}` 等分量截到 200 UTF-8 字节 (不切开多字节字符), 但不截断渲染后的路径分量; 可选组 `[...]` 内直接占位符全空则整段丢弃, 有一个非空时其余输出空串. 普通占位符缺失回退 `Unknown`. **段名按 Windows 创建结果对齐**: 每个路径段去掉段尾的 `.` 与空格, 控制字符替换为空格 — 创建与 `os.path.abspath` 对段尾字符的处理不同, 不对齐会让索引记录磁盘上不存在的名字; `.` / `..` 原样保留给逃逸检查. **逃逸防护**: 校验对渲染结果做 realpath (跟随符号链接), 相对模板的真实写出路径必须在本库内 (`ALLOW_ALL` 也不例外), 绝对模板必须位于本库或 `safe_dirs` 内, 否则 `ValueError`; 多盘分存要求目标盘在 `safe_dirs` 内. 细则见 `organize/path_templates.py`.

## 系列补全

三张表: `series_catalogs` (按 DMM 系列 ID 唯一的清单, 记刷新时间与错误)、`series_catalog_links` (本地 `series` 到清单的关联, 解析不出系列 ID 时 `catalog_id` 为空并记原因)、`series_catalog_works` (清单里的作品, 番号大写, 含封面外链、`is_new`、`in_source`). 作品的状态 (有视频 / 只有资料 / 没有) **不落库**, 读取时按番号与 `Metadata`、`MediaFile` 现算 (`metadata_number_matches`), 因此刮削或整理后无需回写; 同号有兄弟条目时每个作品只留一行, 状态取最好的. 作品番号入库前经 `crawlers/work_number.py::canonical_number` 规范成 `字母-至少三位数字` (去门店码前缀与 so / sp / tk / hd 后缀), DMM 配信行与 r18 行才能与本地番号对上并去重. FANZA 限定版 (字母部分以 DK / TK 开头、去掉后的番号也在清单里) 读取时现算, 不落库, 不计入各类计数与「刮削缺的全部」, 系列页默认折叠. 封面网址照存来源给的; 图片不进 `Resource`, 由 `series_refresh` 缓存到 `{data_dir}/series-catalog/<番号>/` (封面、剧照与 `info.json`, 每部 ≤ 5 MB, 数据管理里单独一类 `series_catalog_cache`, 见 `media/series_catalog_cache.py`): 封面按各来源行的候选依次试 (下架片的配信封面被 DMM 换成 NOW PRINTING 占位图时, 同号通販行的往往还在), 占位图判据与片库图片相同; 候选全是确定没有 (占位图、非图片、4xx) 记 `not_found`, 页面显示「未找到图片」, 隔 7 天再试; 有临时失败 (连接、超时、5xx、429) 而没拿到封面记 `failed`, 封面到手后剧照临时失败记 `stills_incomplete` (补剧照不重下封面), 两者按 `info.json` 的连续失败次数指数退避重试 (1 小时起, 封顶 7 天); 确定没有含 403 (Cloudflare 质询类 403 多半是临时的, 7 天后的重试会再试)、超 5 MB 预算 (`download(failure_out=)` 报出)、TLS 校验失败与重定向超限; 新结果是 `failed` / `not_found` 而旧的是 `cached` 时保留旧文件与旧信息; 目录名清洗后与番号不同的加番号哈希后缀; 刷新时连续 5 部作品第一次尝试就 `failed` 就停下本次下图 (重试中的不计). 片库里已有同号 `Metadata` 的作品 (`library_covers_by_number`) 不下图, 接口给 `metadata_id` / `library_cover_url`, 页面用片库影片的封面. `MediaMetadata.series_id` 由 DMM 配信与 r18 映射写入, 随 raw 快照保存, 供解析系列 ID 使用.

**作品种类** (`series_catalog_works.kind`: 正片 / 分割版 / 合集 / 重发 / 版本) 落库, 只影响清单, 影片自己的 `series` 字段与片库查询不受影响. 非正片与「其它发行形态」一样不计入各类计数、新片提醒与「刮削缺的全部」, 系列页默认折叠 (接口的 `limited` 是两者的并集, `limited_kinds` 按种类拆开, 其它形态记作 edition; 总览里正片为 0 的清单默认不列, 开关旁写明各类清单数, 详情页此时直接显示全部). 判定在 `handlers/series_classify.py`: 每次刷新后与 `reclassify` 任务整个清单重跑 `crawlers/series_kinds.py` 的规则 (原片是否在清单里是依据, 新作品会改变旧作品的结果), 规则定不下的才问大模型 (`llm/series_kind.py`, 门槛固定 0.8, 不跟调查重的门槛变, 没配或请求失败按正片, 下次再问); 来源 `manual` 的永不覆盖. 片长与分类来自 r18 镜像 (`series_catalog_works.runtime_mins` / `category_ids`), DMM 系列接口不带; 规则口径变了就加 `RULE_VERSION`, 版本低的大模型答复会重问.

**D 后缀版本** (RULE_VERSION 2): 号码数字相同、字母只差结尾 D (`RB-910` / `RBD-910`) 的两条, 标题相同就判后发售的为版本; 「标题相同」除规范化标题 (去系列名后 >= 6 字) 相同外, 原始标题 (只做 NFKC、空白、打码符号 ●○◯× 规范化, 不去系列名) 完全相同且非空也算, 因为系列名占大半时去掉后只剩几个字 (`奴●色のステージ40` 去系列名后是 `40`). 人工种类不动.

**同一部作品只留一条** (`crawlers/series_numbers.py`): 清单作品来自 DMM (番号由 cid 推出) 与 r18 (取 dvd_id), 同一 cid 可得到不同番号 (`24vdd015` 是 DMM 的 VDD-015、r18 的 RDTD-174; `atad038` 是 ATAD-038 与 ATA-038), 配信 cid 拆出的番号还可能带门店码或商品尾巴. 规则: `repair_number` 去门店码 (`55T28-582` -> `T28-582`, `55T38-64` -> `T38-064`) 与商品尾巴 (`SSIS00195RE-1` -> `SSIS-195`, `1SVVRT00041REJO-1` -> `SVVRT-041`); 同 cid 或修正后同号的条目并成一条, 留与 cid 去门店码后番号一致的 (其次修正前后不变的、番号短的), 缺的字段由并掉的补, 首见时间取最早, 有人工种类的带过来. 不同 cid 不同号的 (RB-910 与 RBD-910) 不并, 归种类判定. BOD / DOD / EC 等版本写法不动. 来源刷新 (`list_works`、`apply_series_works`) 每次都做; 存量由迁移 `c4b12e7a9d35` 一次并好. 已知没处理: cid 位数拆不出的 (`55t038003` -> `T0-38003`).

**关联口径**: 本地系列与清单的关联只在名字对得上时成立 (`crawlers/series_link.py`: 规范化后相同、包含或足够相似); 名字对不上、且清单上另有名字对得上的本地系列时是联动作品 (系列名取自别的站, DMM 登记在另一个系列下), 不关联、记为未解析. 无效关联 (系列没有影片、指向已删的系列或清单、联动作品错挂) 由全部刷新开头与 `prune_links` 任务清掉; 系列合并时关联随目标走, 不留重复. 清单不依赖本地系列关联存在 (清掉关联、系列没了影片后清单照留), 总览与订阅 / 新片页按清单 id 也进得了详情 (`by-catalog`); 按名字解析不出 DMM 系列 ID 的本地系列用本地影片反查清单 (影片番号大多落在同一清单里, 名字对不上要求更严, 仍过联动作品判定, 见 `db/repos/series_catalog_links.py::catalog_by_films`). AI 重制 (cid 以 `ai` 结尾或标题带 AIリマスター) 判为重发, 不要求原片在清单里; 只剩非正片的清单总览默认不列, 开关显示.

## 刮削来历

`scrape_provenance` 每部影片一行 (主键即 `metadata_id`, 外键 `ON DELETE CASCADE`), 记录各刮削步骤最近一次执行时所用设置的指纹与代码版本, 用于在改设置或升级代码后回答「哪些影片是按旧设置、旧代码得到的」. 步骤表是契约: `observability/provenance.py::STAGE_RULES` 列出每个步骤的设置路径 (路径取自 `HotSettings.model_dump(mode="json")`), 设置归属的增减必须同步修改该表; 不影响结果的设置 (网络、并发、日志、凭据) 不进任何步骤, 理由写在该模块注释中.

- **步骤**: `aggregate` (查站与字段汇总, 含打码还原)、`translate`、`images`、`legacy_nfo`、`nfo_write`. 各步骤独立更新, 只有最近一次实际执行的步骤才有条目: 刮削对本次没跑的 `translate` / `legacy_nfo` / `images` (含图片物化失败) 删掉旧条目 (`record_provenance` 的 `drop`), 因为旧记录对应的结果已不在库里; `nfo_write` 归整理, 刮削不动它.
- **指纹**: 先对整份热配置脱敏 (`redact_hot`), 再按步骤读取设置值并展平为「叶子路径 -> 值」, 对键排序的规范 JSON 截取 sha256 的前 12 位. 指纹与保存的值同口径, 轮换凭据不改变指纹, 凭据从无到有会改变.
- **持久化**: `stages` 为 `步骤 -> {fingerprint, at, task_id, code_version}`, `values` 为 `步骤 -> 展平的设置值 (脱敏)`; 行级的 `code_version` / `task_id` / `updated_at` 采用最近一次写入的值. 查询过期影片时用 `values` 与当前值逐键比较得到改动的设置路径 (`changed_keys`).
- **写入点**: 只经 `handlers/_common.py::record_provenance` / `record_provenance_by_stage`, 采用**任务实际用的那份配置**: 刮削每步各记自己取到的那份 (聚合与旧 NFO 是处理器构造时那一代的, 翻译与图片是各自开始时的), 整理按文件取的那份; 没注入 `HotSource` 的处理器记构造时那份. 取的时机见 [task-system.md](task-system.md) 「任务中途取设置」. 刮削成功写库后记录 `aggregate` / `translate` / `images` / `legacy_nfo`; 整理写出 NFO 后 (`apply_file_operations`) 记录 `nfo_write`. 写入失败只记警告, 不影响所在任务.
- **未覆盖**: `rating.*` 由仓库读取进程内当前值, 不属于处理器持有的配置, 不进指纹; 水印在整理落盘时叠加, 列入 `images` 是因为刮削时不记录整理, 改水印会使 `images` 记录过期而实际效果要待整理才体现; 刮削不再超分, `sr.*` 不进指纹: 批量超分 (`handlers/poster_upscale.py`) 把所用参数记在资源的 `sr` 标记里, 参数变了由该任务的 force 重做.
- **代码版本**: `build_info.py::code_version`, 取得顺序见该模块文档. 打包版依赖 `scripts/write_build_info.py` 在 PyInstaller 之前写出 `amane/_build_commit.py`, 两个打包脚本已调用; 容器镜像经构建参数 `AMANE_BUILD_COMMIT` 传入. 新增打包路径必须同样调用, 否则回退为包版本号, 无法区分同一版本号下的不同提交.
- **重做**: `POST /api/provenance/redo` 按步骤为选中的影片 (或该步骤设置已过期的全部影片) 派发任务, 对应在 `api/support/provenance_redo.py`: `aggregate` 为不带缓存的刮削, `translate` 为只带 `metadata` 缓存的 `parts=[translation]` 刮削, `images` 为 `parts=[images]` 刮削 (两者都不请求来源站),  `legacy_nfo` 为带旧 NFO 导入的刮削 (取最早挂载的文件, 没有文件的影片跳过), `nfo_write` 为对库内文件的整理 (只含没有设整理去向的库的文件; 整理按库的当前路径模板落盘, 模板改过则文件移动). 整部刮削每次都重新记录聚合步骤; 按部分重刮只记范围内的步骤 (`translate` / `images` 的重做不更新聚合记录, 范围外步骤的旧记录原样留着). 去重: 同番号已有 QUEUED / RUNNING 的刮削且其缓存组合不弱于所需 (整步重做包含重译与图片) 才不重复派发, 不覆盖排队任务的载荷 (`submit_redo_scrapes`); 整理按文件判重 (`active_organize_file_ids`). 步骤没有真正执行 (例如翻译已关闭) 时, 重做刮削会删掉该步骤的旧记录, 该片不再算受影响, 也不会一直重做不掉.
- **接口**: `GET /api/provenance/summary`、`GET /api/provenance/stale` 与 `POST /api/provenance/redo`, 见 [api.md](api.md).

## 第一层来源库的取代链

`sources.db` 的 `snapshots.superseded_by` 指向取代它的新行. 清理 (purge) 把旧行打包移走后, 链上可能出现指向不存在的行的断头指针; 目前 src 里没有代码按 `superseded_by` 去取目标行. 以后做时间线时, 要能跳过不存在的目标行 (取不到就当链在此处结束), 不能把它当错误.

## Resource (一等存储, 非缓存)

`Resource.url` UNIQUE, 作**通用 locator key**: 原始外部图用真实外部 URL, 派生裁剪用合成串 `derived:{sha256(src_url)}:crop:{args}`. 手动裁切写入派生 Resource: 海报替换 `poster_urls`, 演员头像前插 `image_urls` 并保留原图; 均**不**修改库路径海报 (ORGANIZE 再复制). (fork) 手动导入的图 (`src/amane/media/user_import.py`) locator 为 `user-import:{sha256}`, `meta.op=user_import` 记原文件名与导入时间: 不按占位判、不被任何清理删掉; 以 MANUAL 前插到字段 (加用户锁, 原值留在后面). 封面 / 海报字段锁着时刮削只用库里首张 (`pipeline.materialize_images` 的 `pin_thumb` / `pin_poster`): 不清洗、不判比例、不换图; 锁着的封面是手动导入的而海报没锁时, 海报一律从它裁. 文件路径相对 `{data_dir}/resources/`, 扩展名取 URL 后缀 (无后缀为 `.bin`, 派生资源由 `ext` 指定); `mime_type` 在入库与就地超分后按内容判定 (见 `src/amane/media/file_type.py::detect_media_type`), 判不出为 `NULL` — 存量行的值可能来自 URL 后缀, 读取方遇 `NULL` 或 `application/octet-stream` 须按内容复核.

`meta` (JSON, 默认 `{}`) 记可逆来源与处理标记: 裁剪记 `{'op':'crop','src':底层locator,'args':str}` (不记内部 URL); `args` 为像素框, 顺时针旋转非 0 时追加 `:r90` — 键必须覆盖角度, 否则换角度命中旧结果. 超分追加 `sr` 标记: 原图 (Resource 文件) 不变, 成品另存 `{data_dir}/resources-sr/`, `sr.file` 记成品的路径 / 尺寸 / sha256 / 媒体类型, `sr.src_sha256` 记所用原图, 另有 `preset` / `outscale` / `output_format` / `jpeg_quality` (细节见 [task-system.md](task-system.md) 「图像超分」). 判裁切直接按原图尺寸. 无 `sr.file` 的旧标记 = 早先就地覆盖了原图 (封面、海报、剧照、裁切都可能有): 批量超分任务**默认**先从 `Resource.url` 重新下载原图写回原位并清标记 (不需要 `force`), 以它为源的自动裁切海报按原图就地重建 (locator 与文件路径不变); 取回失败的在 `meta` 记 `sr_restore_fail` (次数与时间) 按 7 天退避; 其它处理标记: `sr_recrop_failed` (手动裁切框等无法自动重建, 记原因, 不再重试), `sr_recrop` (待按原图重建的派生资源)、`sr_place_pending` (成品已有但库内放图失败, 下次只重试放图). 对外 (URL 不变) 有有效成品用成品, 否则用原图.

**剧照下载的取舍与存档兜底 (fork)**: `ResourceStore.acquire_extrafanart` 按站键顺序逐站下载, 某站至少下到一张就胜出. 三处收紧: (1) **整站提前停**: 一个站最前面 2 张都按「已下架」(重定向到占位图、命中占位图哈希、404 / 410, 含上一轮已记为占位的行) 拒收, 就不再请求它其余同类别的地址 (DMM 的 `jp-N` 剧照与 `xxx-N` 小样图是两类, 互不牵连), 直接换下一站; 超时、5xx 等瞬时失败不算已下架, 不提前停 (`acquire(verdict_out=)` 报出拒收原因). (2) **小图过滤**: 剧照 (`fanart` 类) 长边不足 400 像素 (`placeholders.FANART_MIN_LONG_SIDE`, `SizePolicy.fanart_min_long_side`, 0 为不判) 的不采用, 判定在 `acquire` 的下载后校验里, 读不出尺寸的不拒; 小样图 (`other` 类) 不判. (3) **Wayback 存档副本 (下架片剧照兜底)**: 所有站都没下到时, 且设置 `scraping.extrafanart_archive_fallback` 开着 (默认开), 取各站地址里的 DMM `jp-N` 大图 (aws 副本按 `dmm_cdn` 规则反推成存档里存在的 `pics.dmm.co.jp` 原址) 在 Wayback 里的快照, 最多前 6 张 (`media/archive_still.py`): 先用 CDX 接口 (`media/archive_still.py::find_snapshot_200`, `https://web.archive.org/cdx/search/cdx?...&filter=statuscode:200&limit=-1`, 服务端按状态码过滤取最后一条; 不用可用性接口: 它只回离给定时间最近的一份, 下架后常是 302 的新快照 (实测 rbk00012jp-1 最近一份是 2026-01 的 302, 更早有 200), 超时还会回与「没有」同形的 `archived_snapshots: {}` 加 `error`) 查该原址有没有 HTTP 200 快照 (答 `[]` 才算没有, 跳过, 连续 2 张没有就整体放弃; 答复解析不了按取不到处理, 不记负缓存), 有则下载 `<时间戳>id_/<原址>` 的原始字节; 查询与下载都走存档门 (同一出站通道串行、间隔不小于 4 秒、429 退避、二次 429 冷却; 冷却中或排队超限直接放弃); 快照下载以 `fail_fast_statuses={429}` 关掉 `WebClient` 的通用 429 短退避重试、`retry_after_out` 带回 `Retry-After`, 429 只在门内按 `Retry-After` 退避 / 熔断 (不再双重重试), 整个兜底另有 300 秒总时限, 写盘、占位图判定与大小 / 长边校验沿用 `acquire`. 资源行的键是合成地址 `https://web.archive.org/web/id_/<DMM 原址>` (不带时间戳, 不能直接请求; 同一张图稳定命中缓存, 之后整理时 `acquire_extrafanart` 先查缓存、不再发存档请求), `meta["archive"]` 记 `service` / `original_url` / `snapshot_url` / `raw_url` / `archived_at`, 孤儿清理按影片的 DMM 剧照地址推出这些键、算作仍被引用. 存档明确答复「没有 HTTP 200 快照」的原址有**负缓存**: 在第一层 `resource_fetches` 以资源键记一条 `archive_missing` (`detail.original_url`), 核对间隔内 (`resource_recheck_hours`, 缺省同占位行的 `PLACEHOLDER_RETRY_HOURS` 24 小时, 0 为不节流) 不再查、按没有快照计数; 查询失败、429、门冷却都不记; 之后同一资源键下载成功的 `ok` 行取代它; 没启用来源库时没有负缓存. 这对应问题台账 Q46 缺口「地址失效 (下架) 时没有改用别的来源的办法, 下载失败也应触发兜底」中**下载阶段的那一部分**; 「下载失败后再请求只补剧照的兜底来源」见下一段. **整理时只在源目录没有旧剧照时才用存档兜底与兜底来源 / 回合新加站的剧照** (`handlers/file._download_images_via_store`, 用户原则: 只补空或失效的剧照, 不覆盖已下好的真图): 有源目录时第一遍只试非兜底站 (`aggregate/stills_rescue.round_added_keys`: 快照带 `_rescue` 或站名在兜底集合里的站, 以及剧照地址等于快照 `scene_images` 的 aurora), 下不到再看源目录有没有旧剧照 (含原地整理时目标位置的剧照目录已有内容, 此时旧剧照查找不再收, 但也不往里混新图), 有就照旧用旧剧照、不调存档兜底、不请求兜底站的图; 都没有才第二遍 (兜底站、存档兜底). 刮削阶段没有源目录, 行为不变.

**下架片「只补剧照」回合 (fork, Q46 的流程部分)**: 触发 = 这次剧照下载一张都没下到 (含上面的存档兜底) 且试过的每个地址都判「已下架 / 占位 / 不可用」: `acquire_extrafanart(report=)` 逐张记结果 (`media/stills_round.py::ExtrafanartReport`; 重定向到占位图 / 占位图哈希 / 404、410 / 疑似占位 / 长边太小 / 不是图片算不可用, 整站提前停跳过的按已下架计; 下载失败而没有「没有」的答复 (连接失败、超时、5xx 等, `acquire` 的 `verdict_out` 带 `transient`) 算瞬时失败, **有一个就不触发**, 免得网络抖动时乱请求). 剧照字段锁着 (含这次刮削范围要保留原值的, 即 `kept_locked` 里有剧照)、没开剧照下载 (没有统计) 时不跑. 流程 (`handlers/scrape.py` 图片物化之后调 `handlers/scrape_stills.py::run_stills_round`, 写库之前): (1) 主路由快照的场景图 (`MediaMetadata.scene_images`, 目前只有 aurora; 带 `_identity` 标记的快照不用; 字段黑名单里剧照列了该站不用), 不发请求; (2) 兜底来源 (`aggregate/stills_rescue.py::round_sources`): 用户这一类型 `rescue_routes` 里的真兜底来源 (按需站是主来源, 不算), 按路由顺序, `rescue_fields` (已减字段黑名单与锁定字段) 含剧照的, 加上 `STILLS_ONLY_SOURCES` (avbase: 常规第三段只补演员, 剧照只在本回合用, 且只读快照的 `verified_stills`, 不读 `extrafanart`; 字段黑名单里剧照列了它就不用); 失效地址里有 DMM 主机的图时, 剧照只有 DMM 地址的 `DMM_STILLS_SOURCES` (`wayback_dmm` / `javtrailers`) 不请求 (报告 `skipped` / `dmm_stills_only`). 请求经 `engine._fetch_one` (`live=True`; 限速、主机门、熔断 / 账号停用 / 预算、缓存快照复用、第一层观测与尝试都同第三段), 每站时限 `RESCUE_TIMEOUT` (不含共享门前排队); 这次刮削第三段已请求过的站不再请求 (通过核对的直接用它的快照, 被丢弃 / 没查到 / 出错 / 超时的不再试). 身份核对 `judge_rescue`, 参照是聚合结束时第三段那组 (`engine._rescue_references` 与借性别的名单, `aggregate()` 返回前存进 `AggregateResult.stills_context`, 不入库); 主群没有任何站视图时引擎用已定值合成参照, 而存进 `stills_context` 时已是第三段采用之后, 这里改用去掉兜底站补上的字段 (`rescue_field_sources` 里的标题 / 日期 / 时长 / 演员) 的合成视图, 与第三段当时的参照一致 (`stills_rescue._without_rescue_fields`). 前两段没有可比参照时一个站都不请求 (`no_reference`). 没过核对的站快照带 `_identity` (excluded) 进 `identity_raw`、记 `excluded_sources`; 过了的快照进 `raw` 并打 `_rescue`. 候选去掉已试过 (失效) 的地址, 失效地址里有 DMM 图时也去掉 DMM 主机的; 逐站下载 (`acquire_probe_first`: 先下第一张, 下不到就弃该站全部, 下到了再并发下其余), 第一个下到的站胜出, 后面的站不再请求. 胜出的站键接在 `extrafanart_urls` **最后** (原有站键与已下好的图不动; 之后整理时 `acquire_extrafanart` 仍按顺序先试前面的站, 轮到它命中缓存), `source_urls` 补上该站页面; 不记 `field_sources` / `rescue_fields` (剧照不是「补上的空字段」, 同 `_append_rescue_stills`), 第二层剧照按站键分组记来源. 每个站的结果进 `rescue_report` (触发原因 `extrafanart_gone`; 第三段已有同站报告的就地更新), 胜出的站 `accepted` (`fields` 含 `extrafanart`) 并进 `rescue_accepted`, 请求过的进 `rescue_sources` / `sites_queried`, 出错的进 `failed_sites`. 本回合真请求到的观测与尝试另写一次第一层 (`_record_sources`), 仍在第二层与主库写入之前. 任何异常只记日志, 不影响刮削.

**按引用回收**: 不是 LRU 缓存. 刮削换 URL / 改裁剪参数后旧条目留到 CLEANUP 回收未引用项 (含派生). 原图始终保留, 删资源 (`ResourceStore.invalidate`) 先删成品再删原图, 成品只要落在 `resources-sr/` 内就删 (哪怕已失效); CLEANUP 的「移除未引用资源」另外清掉 `resources-sr/` 里没有任何记录登记的文件 (记录已删、输出格式换了遗留的). 防误删三道: 修改时间不到 30 分钟的文件一律跳过 (不论文件名, 可能是正在跑的超分刚写出、还没登记的成品); 删除前对该路径再查一次库确认仍未登记; 用 `os.walk` 遍历且不跟随联接点 / 符号链接目录 (剪枝), 每个文件先解析真实路径, 不在 `resources-sr/` 根内的跳过. `sr_path` 同样要求记录里的相对路径解析后仍在根内, 计入 `resources_removed`. 见 [task-system.md](task-system.md) CLEANUP. `content_hash` 兼作 ETag, 见 [api.md](api.md); 同一 locator 的写入按 locator 串行 (`ResourceStore._serialized`), 先写文件再写记录, 二者恒对应盘上那份字节.

## 图片向量 (`media_embeddings`, sidecar)

语义检索的派生数据, 可随时重建: 存 `{data_dir}/embeddings.db` (独立 SQLite, 不经 Alembic, 删除文件即关闭功能). `semantic_models` 按 `(name, version, dim)` 注册模型, 其 id 是向量的命名空间; `media_embeddings` 每 `(条目, 模型, 图片 locator)` 一行, 存 `kind` (`cover` / `still`)、`content_hash` 与 L2 归一化的 float32 字节串. 封面取 `poster_url` 优先、`thumb_url` 兜底; 剧照取 `Metadata.extrafanart` 中第一个有已落盘 Resource 的站点 (与 `ResourceStore.acquire_extrafanart` 的取舍一致), 按 `content_hash` 去重; 没有封面的条目不建向量. 跨库无外键: 删除条目在主库提交后再清 sidecar (清理失败留下的孤儿行由下一次完整索引删掉), 图片字段变化由 `Repository.set_media_hook` 通知, 只删 url 或 `content_hash` 变了的行; 就地超分只改 `content_hash` 与媒体类型, 建索引时据此重算. 检索时整表装载, 缓存键为 `(条数, 最后写入时间)`; 筛选条件先由主库解析成条目 id 集合, 再据此屏蔽向量索引的行.

## 分类索引 (爬取侧投影)

`Metadata` 上的 `actors` / `tags` / `directors` (JSON list) 与 `studio` / `publisher` / `series` (标量) **仍是刮削聚合、NFO、路径模板的真值来源**. 分类实体表 + 关联表是**查询投影**: `upsert_metadata` / `update_metadata` 写入后重建 (按 name get-or-create; list 字段带 `position` 保序, 值等于真值列表下标).

写入时先清洗 `Metadata.actors` 的 `name(alias1, alias2)` 形式: 展示名留真值, 别名并入对应演员的 `ActorAlias` 行. 名字已在爬虫侧收成落库取值 (见 [crawlers.md](crawlers.md) 影片出演者), 聚合与落库拿到的是同一份规范名. 每个名字经 `resolve_actor_by_name` 解析 (展示名精确命中 → 别名唯一命中 → 歧义 / 无命中以名字本身为展示名新建实体), 因此站点给的**裸别名**会折到已认定演员, 不再另建重复实体; block 判定在解析前后各执行一次. 影片名单顺序由第一成功源锁定, 其后已抓源按展示名填空性别. 写入时若带 `FilmActor.gender`, 只对 `Actor.gender == unknown` 且 gender 未锁的行填空, 不覆盖已有值, 不写入 `field_sources`. `Metadata.actors` 存库始终是展示名, 站点 `raw` 快照保留原始带括号形式.

用户对爬取侧分类的改名 / 合并 / 删除意图落在 `FacetRule` (按 `(kind, source_name)` 唯一), **不**修改投影表本身:

| action | 含义 |
|--------|------|
| `alias` | 源名映射到目标名; **表内保持单跳规范形** (写入时压缩入边, apply 不递归). 演员不使用该规则, 由 `ActorAlias` 行承担 |
| `block` | 源名永久剔除; 指向该名的 alias 入边一并压成 block |

`FacetRule.origin` (`manual` / `r18dev`, 旧行迁成 `manual`)、`evidence` (JSON, 可空) 与 `source_key` (自动规则来源名的比对键, 带索引, 手动行为空; 刮削时精确规则与实体都没命中的片商 / 发行商写法按它找同键的自动规则) 区分规则来路: 界面与接口建的都是 `manual`; 「同步片商 / 厂牌名」按 r18dev 牌子算出的单跳 alias 是 `r18dev` (只有片商与发行商), 依据记 r18dev 的表与 id、数据包导入时间 (只在表与 id 变化时才更新)、代码版本. 自动规则可整批重算 (只动 `r18dev` 行, `evidence` 里只有表、id、按片统计 (`by_film`, 按片写的规则才有)、争用 (`contested_with`)、孪生 (`twins`, 两个孪生牌子并成一个时记并起来的全部 id)、显示名退位 (`display_fallback`: `wanted` / `used` / `contested_with`) 参与「是否变了」的比较, 所以重跑零变化), 人改了自动规则的去向或把它压成 block 时这一行转成 `manual`; 手动行自动重算一律不动. 另有四张表: `facet_film_rules` (逐片结论: metadata id + 字段 + 来源名 → 显示名, 唯一键 (kind, metadata_id, source_name), 带 `task_id` 与 `previous_target`; `created_at` 是这一行写进表的时间 (改写目标不更新, 撤回补回的行按补回时间, 界面叫「写入时间」), `task_id` 是最后一次写它的任务; 一部片可有几条 (改前的名字加各站快照里的写法); 刮削写入先套它, 撤回时恢复), `facet_rule_changes` (同步写规则时记 added / changed / removed 的前后值与 `task_id`, 撤回按它恢复规则) 与 `facet_name_reverts` (撤回后给涉及牌子记的「撤销过」标记: kind、task_id、名字比对键; 有标记的牌子同步跳过, 接口 `GET/DELETE /facets/names-reverts`) 与 `facet_film_rule_removals` (同步写逐片结论时为了不把新值改回去而删掉的兄弟结论 (同一部片同一字段、来源名恰好等于新目标的那行) 删之前记在这里, 带 `removed_by_task_id`; 撤回那次同步时补回, 这部片这个来源名现在已有结论的不补; 影片删除、手动写入取代结论时一并清掉; 删除记录不会自动过期, 对应的那次同步不撤回就一直留着). 逐片结论只读接口 `GET /facets/film-rules` (按 `kind` 筛选、`offset` / `limit` 分页, 新的在前), 界面在「片商 / 厂牌显示名」面板的「逐片结论」页. 同步结果 (每类) 另有两个提示: `snapshot_mismatches` (r18dev 数据包更新之后、片重刮以前, 片快照里的牌子编号和同步现查的不一致: 同步这一轮按快照里的编号判断这些片 (固定按 (类别, 影片 id), 同号的兄弟条目互不影响), 与刮削核对一致, 名字与规则不来回改, 只列番号、快照牌子、现查牌子提示用强制刷新 (不用元数据缓存) 重刮 (普通刮削复用库里的 r18dev 快照, 牌子编号不会更新), 列出的片不写片级改动、不记逐片结论、不进已有结论的复核; 只在同步查到这部片时才比 (一次读出快照编号, 按需比, 不为没用到的片多查 r18dev); 不列: 同一牌子的两个编号, 以及快照记的行 (`external_id`) 和现查选中的行 (`content_id`) 不同的片 (刮削按片长重选行, 重刮也不会变); 现查认不到、分不清哪一行的片按快照编号判断但不提示 (边角: r18dev 里已经没有这部片时, 现在也只固定、不提示; 要提示得让 `_fetch` 多返回「分不清」标记, 暂不做); 取值站是 dmm 的片不查, 与刮削同一口径; 取值站是 r18dev 的片不固定编号 (值本身可能已旧), 单独标出 `r18_sourced`, 同步照现查的牌子改; 这类片只列出同步真正查到的, 这是按需比较的取舍; 边角: 被冻住的片仍会影响 `plan_by_film` 的统计 (争用牌子只靠它启用、名字被记为处理完); 预演的逐片结论条数是预计, 真跑可能比预演多) 和冲突清单里的 `suspect` (已有按片规则的名字下指向别家的片比本家 (名字下现在指向规则牌子的片、规则写下时认到本牌子的片、原始快照里取值站写着这个来源名且在 r18dev 里属于规则牌子的片, 三者取最大的) 还多: 规则牌子可能有误, 只提示不改规则, 排在冲突清单最前面). 显示名映射的算法在 `db/facet_names.py`, 任务见 [task-system.md](task-system.md) `FACET_NAMES_SYNC`.

`tags` 存译文 (见 [llm.md](llm.md) 标签译名表), 原文只在 `raw` 的站点快照里; 译名表 `tag_translations` 是译名的唯一来源, 与 `Tag` 实体分开: 改译名经标签改名 / 合并路径落到影片.

演员简介分层 (用户 2026-12-10 定的数据三层): **第一层**是 `Actor.overview`, 只存站点原文或用户手写并加锁的文字, 翻译从不改它; 来源站、网址 (`source_url`, 维基的主机名即语言版本) 与抓取时间 (`fetched_at`) 在 `Actor.raw[站点]` 快照里, 只有 `raw[field_sources.overview]` 里的简介规整后等于当前简介才算它的来源 (`db/actor_overview.py::overview_source`), 手写或合并带来的记为手写 / 来源不明, 站点留空; 快照没有 `fetched_at` 就是没有, 界面不显示. **第二层**是 `actor_overview_translations`, 主键 `(actor_id, source_hash)` (`source_hash` 是规整后原文的 SHA-256), 记 `status` (`ok` / `failed` / `skipped`)、`source_lang`、`translated_text`、`model` (翻译时实际在用的模型)、`prompt_digest`、`translated_at`、`error_kind`、`attempts`; 原文变了哈希就变, 旧译文自然对不上, 原文改回来又对上; 合并演员时记录按哈希并到目标演员, 清空档案时一并删除. **显示值**由 `display_overview(actor, row)` 计算 (译文对应当前原文且 `ok` 时取译文, 否则取原文); API 的 `overview` (另附 `overview_source` 与 `overview_translation`)、列表状态与筛选 (同一套「记录是否对应当前原文」口径, 被锁定的简介不算待翻译)、`actor_push` 推送都走它. `actors.overview_hash` 是原文哈希列 (ORM 写入事件维护, 迁移回填), 列表按翻译状态筛选在 SQL 里与译文表 join. `actor_push_marks` 记「上次写到服务器上的简介文本」的摘要 (规整换行与空白后): 推送前先看服务器现在的文本, 与记录一致才在我们的文本变化 (如译文生效) 时覆盖; 不一致说明有人手改过, 不动 (除非 `force`). 没有记录时, 服务器文本规整后以原文开头、其余只是资料块 (任何版本) 才认作旧版推送并换成译文. 锁定只防重刮覆盖原文, 不挡翻译; 只有用户手写并加锁的文字 (`kind=manual`) 记为 `skipped`. 来源语言以来源为准: 维基网址 `zh` 版不翻译 (其中夹的假名是人名与作品名, 不当日文), 只按目标变体做简繁转换; `ja` / `en` 翻译; 网址没有语言时看字符证据 (纯汉字判不出, 不送翻译); `force_lang` 可手动按日文 / 英文翻译. 译文与原文相同或仍像来源语言记 `failed` (`invalid_output`). 迁移降级只删这两张表, 原文不受影响. 翻译前对人名做占位符保护与译后校验 (见 `llm.md` 的「人名保护」): 必需人名被改且重试仍不合格记 `failed` / `error_kind=names_altered`; 强制重译被挡下时保留原有 `ok` 译文, 仅原记录上 `attempts` 加一并写 `error_kind=names_altered` (状态仍是 `ok`).

规则对六个分类真值字段执行 (不修改 `raw`), 两处生效: **取值期**在聚合沿字段链选值时收敛 (被剔除的取值不算命中, 继续回退) 于系列 / 制作商 / 发行商 / 标签 / 导演五个字段; **写库期**在投影重建之前再执行一次, 兜住演员、PATCH / merge 这类不经聚合的写入. 演员不走取值期: 规则登记实体展示名而源站只给原始名, 解析要查别名表, 因此演员被剔除后仍只会落库为空, 不回退. 目录 API 的 rename / merge 对非演员写 alias 并修改已有 Metadata, delete 写 block 后从真值剔除再删实体. 三条治理路径均按最终真值维护投影, 仅批量写回变化的真值列; 实体改名后须独立判断投影是否仍有效, 真值未变不代表关联可保留. `user_tag` 与刮削隔离, 硬删且不写入规则表. 名称大小写敏感, 与源站原样一致; 写法差异只经「比对键」判定 (见下), 不改写已存的名字. `Actor` / `Director` 为一等实体, 无影片关联时**不自动删除** (导演例外, 见下), 用户显式删除时删除实体并写 block. 标签 / 制作商 / 发行商 / 系列 / 导演 ((fork) 台账 Q210; 演员不在内) 在影片写入 (刮削、重刮、手动编辑) 时, 这部片刚换掉的旧名字若已没有影片在用、用户也没动过, 在同一个写事务里删掉 (`db/repos/orphans.py::prune_dropped_facets`, 判定同下; 例: 重刮把系列名从「レ●プ」还原成「レイプ」后旧写法不再留成影片数 0 的空壳). 按整类清理孤儿实体只走 `POST /maintenance/orphans` (默认 dry_run, 删除前自动备份, 队列有排队 / 运行中任务时拒绝): 只删既没有影片引用、也没有用户动过或人物资料的 (收藏、分类规则 / 查重记录引用、演员的用户标签 / 锁定字段 / 别名 / 推送记录 / `raw`·`field_sources`·`provider_ids`·`image_urls` 任一非空、系列已关联 DMM 清单; 拿不准算动过), 判定见 `db/repos/orphans.py::scan_orphans`. 删 `Metadata` 时清理关联 / 评论 / 用户 tag 挂载, 人物与目录实体保留.

`directors` / `tags` / `studios` / `publishers` / `series` 另有一位用户手工状态 `is_favorite` (收藏): 与投影重建正交 — 重建只按 name get-or-create, 改名与规则都不清它, 合并时源的收藏并入目标, 删除随实体消失. `actors` 与 `user_tags` 没有这一列: 演员收藏与影片收藏一样由 `feature_tags.favorite` 名的用户标签挂载表达, 不写实体列; 导演没有标签挂载点, 与其余分类实体同列. 见「用户注解」.

### 比对键与重名查重

`Actor` / `ActorAlias` / `Tag` / `Studio` / `Publisher` / `Series` 各有 `match_key` 列 (索引, 非唯一), 值为 `utils/name_key.py::match_key(name)`: NFKC、大小写折叠, 删除空白、中点、引号撇号、句点、顿号逗号斜线、连字符与波浪线、不可见字符 (类别 Cf 与变体选择符), 汉字转简体字形, 括号统一为圆括号, 片假名长音保留; 幂等. 简体字形只用于比较, 不改存库的名字. 列由 ORM 的写前事件 (`db/models.py` 末尾) 维护, 创建与改名路径都覆盖; 迁移回填存量.

比对键只用于判断「是不是同一个」, 且只在自动写入 (`WriteMode.AUTO`, 刮削) 时用于归一; 手动写入 (PATCH、合并等) 保留用户写的值. 写库期, 片商 / 发行商 / 系列套完规则后若库里没有同名实体、但有同键实体, 改用该实体的名字 (同键多个取影片最多, 再取 id 最小; 沿用名再套一次规则, 被剔除时保留原值); 标签逐个同样归并后去重保序, 属于 `parsing/file_info.py::VR_TAGS` 的写法不归并, 同键候选里有 VR 写法时只归到它 (VR 判定要求标签整体等于该词表). 演员在别名唯一命中之后、新建之前按展示名或别名的键唯一命中, 多个命中按歧义处理新建 (只命中展示名的同键重复实体除外: 归到影片最多的, 不再新建第三个); 人工在旧 NFO 字段审核里选定的值 (`resolve_nfo_review`) 同样按键归一, 免得选了 NFO 里的写法就新建同键实体; 名字不含汉字或假名 (纯拉丁字母, 如大小写不同的两个英文名) 时不按键解析.

`FacetDedupReview` (`facet_dedup_reviews`) 记录每一组重名: `names`、`counts` (影片数快照)、`suggested_canonical`、`confidence`、`reason`、`source` (`key` / `rule` / `llm` / `sougouwiki` / `manual`)、`status` (`pending` / `merged` / `rejected` / `auto_merged` / `undone` / `renamed`)、`decided_canonical`, 以及 `affected` (`MergeRecord`: 被并掉的名字、每部影片合并前后的该分类取值、按顺序记下的规则变化 (含入边压缩改写)、演员并入的别名行与被并演员原来的别名、被改名实体的原名), 撤销依据于此. `renamed` 是用户手动改演员展示名时留下的标记 (`source=manual`), 不进审核页, 只让 sougouwiki 之后不再改这个展示名. `rejected` 与 `undone` 的名字集合及其子集不再被查重提出; 新组里有两个以上名字同属某个这样的集合时不自动合并, 整组转待审. 流程见 [task-system.md](task-system.md).

### 演员身份与人物元数据

身份是 **ID 锚定的名字映射**, 不是独立身份图:

| 层 | 角色 |
|----|------|
| `Metadata.actors` | 影片刮削 / NFO 真值 (解析后的展示名) |
| `Actor.id` | 人物宿主 (任务、关联、人物字段); `name` UNIQUE **展示名** |
| `ActorAlias` | ID→名称一对多映射 (查找 / 搜索 / 展示); `(actor_id, name)` 唯一, `name` 列**不全局唯一** |
| `ActorFieldReview` | 演员刮削多来源取值无法定论 (`conflict`) 或站点结果被判疑似错人 (`suspect`) 的待审行; `(actor_id, field)` 唯一, 每次刮削整组替换待审行, 暂无审核入口 |
| `CostarRecord` | 第二层: 名单不空时, 主名单之外的非男共演 (别的来源列了) 的处置与依据: `status` (`adopted` 至少两个独立来源列了已补入 (或用户采纳, `reason=approved`) / `source_gone` 用户采纳了、但最近一次刮削各来源都找不到他, 没补进名单 (来源再列他时回到 `adopted`) / `pending` 单源或身份定不下 / `revoked` 用户撤回; 撤回与采纳的行整组替换时保留)、`reason`、来源键 `sources`、站点组 `groups`、各来源写法 `written`; 每次刮削按当时的 raw 整组替换, `(metadata_id, name)` 唯一; 各来源的原始名单仍在 `Metadata.raw` (第一层). 判定见 `aggregate/rescue.py::judge_costar`, 任务系统文档「共演补充」 |
| `ActorIdentityRecord` | 第二层: 演员刮削时每个站点结果的身份判定 (`evidence` 作品证据、`status` 处置、作品重合数 / 页面作品数、原因、被判定快照的 `fetched_at`); `(actor_id, site)` 唯一, 每次刮削整组重算替换, 原始结果仍在 `Actor.raw` |
| `ActorCorrection` | 第二层: 对演员别名与字段的纠正记录 (别名行移出时的名字与位置, 字段回退前的值与来源, 原因与依据); 由存量核对脚本经仓库层写入, 每次执行一个 `batch_id`, 可按批次还原 (字段当前值已变则跳过) |
| `FacetRule(actor, block)` | 名字永久剔除 (演员仅此一种规则) |

展示名**不写入** `ActorAlias` 表 (恒等约束); 切换展示名 = 旧展示名入表 (追加末尾)、被选中的别名行出表、存量 `Metadata.actors` 批量改写为新展示名 — 一次操作, 无需维护映射规则.

`Actor` 另存人物元数据 (`gender` / 生日 / 身材 / 简介 / `image_urls` / `provider_ids` / `source_urls` / `raw`). `gender` 的 `unknown` 视为标量空位, 可被刮削填空或手动修改覆盖; `birthday` 与 `Metadata.release` 同为 `YYYY-MM-DD`; `image_urls[0]` 是主图 (详情 / 头像墙), 用户可编辑次序; 头像裁切以其为源, 结果前插并保留原图.

档案刮削**不修改** `Actor.name` (唯一例外是 sougouwiki 的最新艺名, 见 [task-system.md](task-system.md) ACTOR_SCRAPE): 各站 `ActorMetadata.name` 与 `aliases` 并入别名行并集, 写回时排除与展示名相同的项, 因此站点的中文显示名不会盖掉已认定的展示名; 别名已锁则整段不写. 并集只增不减: 站点给过的名字删掉后会被下一次带缓存的刮削写回, 冻结靠别名锁. 多站 `source_url` 聚合为 `source_urls` (site→url, 先到先得). 实体 merge 保留 target id: 先把源演员的名字并入 target 别名行, 再把人物字段填空并入. 实体 delete 对展示名与其**独有**别名写 block 行 (被其它演员引用的共享名不写, 避免误伤), 别名行随实体显式删除, 不依赖 SQLite FK pragma.

## 用户注解 (与爬取隔离)

`UserTag` 经 `MetadataUserTag` / `ActorUserTag` 分别挂载到影片与演员, 两张关联表结构相同、均不保序; 收藏只是其中一条按名称锚定的标签, 没有独立列. `Comment` 绑定于 Metadata. 挂载与卸载都只经批量端点, 语义见 [api.md](api.md). `FacetKind.USER_TAG` 的 count 恒为**关联 Metadata 数**, 演员挂载不参与 (与其它分类的 count 口径一致). 刮削路径**绝不触碰**这些表.


**演员「各站已查、来源没有资料」(`actors.data_exhausted_at`)**: 演员刮削 (含 `offline` 离线重算, 同条件、不联网) 结束时, 该查的站都查过 (没有失败、没有退回旧快照), 有站点身份核对通过 (`accepted`), 而头像、生日、简介仍都为空 (单片演员、新人), 就记下判定时间; 之后不再满足则清掉. 期内 (`actor_scraping.cache_max_age_days`, 默认 30 天) 缓存复用不再因快照过期 / 没有取得时间重抓 (`ActorScrapeHandler._expired_snapshot_sites`), 满期照常重查. 演员列表 / 详情接口返回该字段; 演员详情在「暂无头像」处提示「各站已查, 来源没有」.

**演员站点失败重排次数 (`actor_site_retries`)**: `(actor_id, site)` 主键, `retries` / `last_retry_at`; 见 task-system.md「演员站点失败定期重排」. 站点后来取到数据 (快照不再带失败标记) 时清掉对应行.
