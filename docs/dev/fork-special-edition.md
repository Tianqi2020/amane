# 特典版 (Q157)

同一番号下, 厂商常发行内容不同的商品: 追加特典影像的特典版 (cid 后缀 `v` / `ex` / `sp` 等, 或另起番号)、分割成两部的版本、重制版, 以及内容相同只是包装不同的版本. 刮削按文件实际片长选与之吻合的商品, 并在结果里留下版次记录; 本文记录跨模块的契约与对上游文件的改动, 字段与签名去源码.

## 分类按数据, 不按后缀表

`crawlers/editions.py::classify` 给一个商品定版次 (`EditionKind`), 判据依次为:

1. 同号、无后缀的是普通版.
2. 标题带特典标记 (`special_marker`) 是特典版; 标题带「リマスター」是重制版.
3. 与同一柜台 (配信 / 通販) 的普通版比片长: 长出 `max(3 分, 3%)` 是特典版, 短出同样量是分割版, 差在容差内是包装版 (内容相同).
4. 没有可比片长时, `v` / `ex` / `sp` 后缀按特典版候选, 其余按包装版.

同一个后缀可以是两种东西 (`sp`: FSDSS-887-SP 比普通版长 50 分、标题不同, 是特典版; GAS-519SP 与普通版等长, 是包装版), 所以后缀只在没有数据时兜底. 后缀不限长度, cid 一律由 `editions.parse_cid` 拆成店铺前缀、前缀、数字、后缀 (DMM 与 r18dev 共用); 无标题标记且后缀不是 `v` / `ex` / `sp` 的商品, 判特典版的片长门槛提到 `max(3 分, 10%)`, 免得商品页片长的小出入把别的后缀 (如 `sptk`) 当成特典版.

另号 (B 类, 如 CAWB-077 / 078) 在 r18dev 镜像里找 (`r18dev/edition_rows.py`): 只用参照行发行日前后 60 天的同片商商品, 要同时满足三条才当作这部片的特典版另号: 演员有交集 (`derived_video_actress`)、去掉特典标记后的整题与参照行相似度不低于 0.8、片长比参照行长. 达不到的只记进 `edition_candidates` 当证据 (带 `_evidence_only`), 不会被选为商品, 也不会触发换行.

## 谁选商品

选择规则 (`pick_by_duration`) 先用严格口径 `tight(rt) = |文件 - rt| <= max(3 分, 3%·rt)` (不用用户的片长容差, 免得默认的 10% / 5 分把 149 分的普通版也判成吻合 163.6 分的文件):

0. 能分开才算贴合: 内容不同的版次要与所有普通版的片长之差大于 2 倍贴合窗口 (`max(3 分, 3%)`), 否则「贴合」只是巧合, 一律走第 3 条 (普通 120 / 特典 125 的文件 123.7 分: 普通版在容差内, 不换).
1. 有普通版严格吻合: 选它 (配信优先, 再取最接近的).
2. 否则内容不同的版次 (特典 / 分割) 里恰好一个版次严格吻合 (同一版次的配信与实体算一个): 选它, 在该版次里取最接近的; 多个不同版次同时严格吻合: 不换 (返回 `None`).
3. 没有任何严格吻合时回落到用户容差: 普通版在容差内选普通版; 否则唯一在容差内的内容不同版次; 多个同时在容差内不换.

分割版 a / b / c 片长相近时不会乱选: 它们是同一版次的不同分片, 只有文件片长落在某一片的严格窗口里才选, 并列时同样不选. `evidence_only` 的商品不参与. 普通版吻合时返回 kind 为普通版的结果 (不是 `None`), r18dev 借此换到带店铺前缀的配信普通行 (只在原主行超出用户容差时; 原主行在容差内时不在普通版之间换, 见下文已知边界).

- **r18dev** (`R18Repository.get_detail(file_duration=..., year=...)`, 查询与重选在 `r18dev/edition_lookup.py::EditionLookup`, `repository.py` 只留 `find_edition_rows` 与 `get_detail` 里各一处调用): 进入重选的门槛是「文件与主行片长不贴合」(`tight_runtime`), 不是「用户容差内对不上」: 默认容差下主行是配信普通版 149 分、文件 163.6 分仍会去同号全部商品里按上述规则重选 (SDDE-733 的核心用例). 查询带严格的 `content_id` 正则过滤 (`cid_regex`, 用 `~*`), `ORDER BY` 带 `service_code` 使结果稳定; 给了年份时只留 ±1 年 (同号复用的老商品不会被选中). 重选包在 savepoint 里, 数据库 / 网络 / 超时一类的错 (`SQLAlchemyError`、`OSError`、`TimeoutError`) 只记 warning (带堆栈)、保持原主行, 后面的查询不受影响; 代码错误照常抛出. 结果的 `edition` 是版次记录 (`EditionRef`), `edition_candidates` 是镜像里内容不同的其它商品.
- **DMM** (`crawlers/sites/dmm_editions.py::resolve_edition`, `DmmCrawler.fetch` 里只留一处调用): 门槛同样是「文件与选定页贴合」(用户容差内但不贴合也去找); 只有按 cid 推导 (多发请求) 仍用用户容差当门槛且要求文件更长. 先在搜索结果里找同号页 (至多 4 页, 有 hint 先过 `hint_conflict`); 通販伙伴按前缀 + 数字 + 后缀并经 `_same_film` 核对后合并. 找不到时用镜像给出的商品, 以选定页的 cid 为锚 (同版次的配信与实体都试, 至多 3 页, 片长贴合或在用户容差内才采用). 只有镜像没配置或查询失败、且文件比标称片长长时才按选定页 cid 加 `v` / `ex` / `sp` 推导 (至多 3 页); 镜像明确查过而没有特典版商品时不再多请求. 选定的页面本身就是特典版时补上版次记录.
- 其它来源不带版次: 它们的片长与普通版相同, 不会被选为标题 / 片长的取值来源.

## 版次记录的去向

| 去向 | 内容 |
|---|---|
| 第一层来源快照 (`metadata.raw[site]`) | `edition` (`EditionRef`: 版次、商品编号、dvd_id、片长、判定依据) 与 `edition_candidates`; 首次重刮时快照多出这两个键, 哈希随之变一次 |
| 标签 | 标题或片长的取值来源选中特典版商品时, 聚合结果加「特典版」(`aggregate/special_edition.py`); 标签在 `data/genre_seed.json` 登记为固定类别 (`keep`), 类别收敛原样保留 |
| 第二层 (`identity_site_verdicts.edition`) | 一站的版次记录 (JSON); 该列在打开 `lineage.db` 时幂等追加 (`store._ensure_appended_columns`), 旧库只加一列. `product_key` 仍是商品键 (`1:sdde733:v`) |
| 第二层 (`field_values.origin = file`) | 找不到商品时的片长, 见下 |
| 标签的约束 | 标签与别的标签一样受 `field_blacklist[tags]` 约束: 给出特典版的站不在标签字段链上时不加 |
| 查重 | 一边 NFO 带「特典版」标签、另一边没有, 两份都不分段 (或分段号相同), 且带标签的那份比另一份长出 `max(3 分, 3%)` (较短的一份算 3%) 时是不同的内容版次, 不算重复 (`organize/duplicates.py`, 时长取 `MediaFile.duration`). 时长缺失、差在窗口内、带标签的更短、整片对 CD1 时判断不了, 走原规则 (两份都是特典版的仍算重复). 查重发生在写 NFO 之前, 所以这条判据实际只在「库里已有的文件带标签」这个方向生效 (新来的文件还没有标签). 不看 `.nfo.bak` 等 NFO 来源: 旧 NFO 没有标签不说明什么 |

## 找不到商品的特典版

文件比标称片长长 (超出容差), 且没有来源给出片长吻合的特典版商品时, 看有没有特典版证据 (`aggregate/special_edition.py::unfound_special_edition`): 文件名里的特典标记, 或镜像里确有这部片的特典版商品 (`edition_candidates`). 有证据时刮削处理器把片长写成文件实测分钟数, `field_sources.runtime` 记 `file_measured`, 第二层来源记 `file`, 依据 (`file_measured:<依据>`) 经 `AggregateResult.field_notes` 写进该字段的 steps (界面的合并对话框有对应文案); 因为标称与实际一致, 不再进「片长不符」待审, 并记一条警告. 只是更长、没有证据的照旧进待审. 这种情形不加「特典版」标签 (没有商品可指).

证据只看正常的来源快照: 旧 NFO 导入的、带降级 / 存疑 / 排除标记的、兜底来源的快照都不算; 镜像里的特典版候选要片长为空或与文件吻合; 身份存疑 (`held_sources` 非空或文件证据没有定论) 时不改片长. 片长核对 (`check_durations`) 只在刮削写库之后、按最终取值做 (`handlers/scrape.py` 里 `upsert_metadata` 与 `finalize_media_file` 之后的那一处调用), 版次选定与片长改写都在它之前; 复验时每秒轮询待审表, 重刮途中没有出现新的待审. 重刮前因旧的普通版标称片长留下的待审, 在这一轮写库后的核对里撤掉 (`test_rescrape_clears_the_stale_duration_review_in_one_step`).

## 影片版本

影片详情的「版本」(DMM 数字版、DVD、MGSTAGE 特典版、DOD 等) 是用户层对商品版次的归类, 只在程序内部用, 不写 NFO. 登记表是设置 `release_versions.categories` (按顺序匹配; 条件为来源站、DMM 柜台、版次, 都留空的只能手动选). 自动识别在读取时现算 (`release_version/detect.py::detect`): 先按 `edition_decision.decide` 定文件版次、去掉降级的快照, 再取片长与文件 (没有时与影片片长) 贴合的商品, 登记表里第一个条件都满足的版本是结果; 柜台只认 DMM 一系, 看详情页地址或商品编号的补零写法, 不看商品图路径. 手动选择存主库 `metadata_release_versions` (随影片级联删除); 选了有对应商品的版本时片长经 `choose_field_source(keep_locked=True)` 改成那件商品的片长并锁定, 撤销手动选择不动片长. 接口 `api/routes/release_versions.py`, 用户文件的事实由 `release_version/service.py::load_file_facts` 读 (与来源追溯的分歧复核共用).

## 对上游文件的改动

合并上游时留意这几处 (其余是新增文件):

| 文件 | 改动 |
|---|---|
| `crawlers/models.py` | `MediaMetadata` 加 `edition`、`edition_candidates` |
| `crawlers/r18dev/{models,mapper,repository}.py`、`crawlers/sites/r18dev.py`; 新增 `r18dev/{edition_lookup,edition_rows}.py` | `get_detail` 加 `file_duration` 参数与重选; 详情带出两个字段 |
| `crawlers/sites/dmm.py` | `fetch` 里一处 `resolve_edition(...)` 调用与 `_edition_hooks`; 版次逻辑全在新文件 `crawlers/sites/dmm_editions.py` |
| `aggregate/engine.py` | `aggregate()` 里 `_sanitize_aggregated_lists` 之前调 `apply_special_edition_tag`; `find_field_disagreements` 调用处传版次分组、降级的站与文件分钟数 |
| `handlers/scrape.py` | `apply_witness_fallback` 之后调 `aggregate/special_edition.py::apply_unfound_special_edition` (一处) |
| `aggregate/models.py` | `AggregateResult.field_notes` |
| `lineage/{store,recorder}.py` | 逐站结论追加 `edition` 列 (并发加列报 duplicate column 时当作已加上); `_origin_of` 认 `file_measured`, steps 取 `field_notes` |
| `crawlers/r18dev/{importer,repository}.py` | 补建索引改按 `pg_indexes` 里的表达式比对 (`index_signature`), 不依赖 PG 自动取的索引名 |
| `organize/duplicates.py` | `are_duplicates` 先按「一边特典版标签 + 实测时长差」判不同版次 |
| `data/genre_seed.json` | 加「特典版」一行 (种子条数测试同步 +1) |
| `web/src/components/metadata/{lineage-labels.ts,merge-dialog.tsx}`、两份 `lineage.json` 与 `metadata.json` | 来源 `file` 与 `file_measured` 的文案 |

## 已知边界

- 镜像里没有任何普通商品行的番号 (如 STARS-859), `get_detail` 找不到主行, 不重选.
- 短于普通版超出容差一律按分割版看待, 不再要求短于一半; 分割版只在文件片长吻合时才被选中.
- `ex` 类商品常只多 10 分钟左右: 文件片长贴合特典版、且与普通版能分开 (片长差大于 2 倍贴合窗口, 即较长一版片长的 6%、至少 6 分钟) 才换; 差得更少的两版分不开, 一律按「普通版在用户容差内就不换」处理.
- 同一番号既有普通版文件、又有特典版文件时, 两份文件共用一个影片条目 (条目按番号 + variant 定): 条目里的标题 / 片长 / 标签取最近一次刮削的那份文件的版次, 另一份文件重刮时会换回去. 要分开管理需用 variant 区分.
- DMM 搜索没有任何同号结果 (search miss) 时提前返回, 不跑版次兜底 (没有选定页可作锚).
- 配信普通版片长不符、而实体普通版吻合时, 会换到实体行 (内容相同的包装版, 不加特典版标签).
- B 类另号只有演员交集、整题相似度与片长三条都满足才确认; 缺演员资料时一律只作证据.
- 页面缓存键是「柜台 + cid」: 搜索结果的网址带 `&i3_ref` 等参数, 自拼的网址没有, 不会重复抓.
- 选定的页面本身就是特典版、在用户容差内但不贴合、又找不到别的版次时, 仍补上版次记录 (标签的依据), 不因为「不贴合」丢掉.
- r18dev 原主行在用户容差内时只为特典版 / 分割版而换, 不在普通版之间来回换 (配信 149 与实体 145 都吻合 143 分的文件时保持配信行); 用户容差外照旧可以换到吻合的普通版.
- DMM 核对实体页后改选第二个配信候选时, 版次查询的镜像锚点跟着换成选中的那个. 镜像里的商品没有片长时按后缀规则决定抓不抓; 镜像查询总时限 15 秒 (`_MIRROR_TIMEOUT_S`), 超时当作镜像不可用.
- DMM 搜索结果里的同号后缀页收紧后才抓: 镜像可用时只抓镜像判为特典版 / 分割版的和镜像里没有的; 镜像不可用时只抓后缀为 `v` / `ex` / `sp` 或单个字母的. DMM 与 r18dev 各自查一次镜像, 共用查询结果留作后续.
- 镜像查询的 `except` 只吞 `SQLAlchemyError`、`OSError`、`TimeoutError` (带堆栈), 代码错误照常抛出.


## 版次: 商品级字段只取同版次的快照 (fork, `aggregate/edition_decision.py`)

同一部片有普通版、AI 重制 (`ai`)、再版 (`re` / `rejo` / `so` / `dod` / `bod`, 标题【再販】廉価版 復刻)、特典版 (`v` / `ex` / `sp`, 标题特典映像 / SP特典版)、包装版 (＋通販限定特典付き)、分割版. `EditionKind` 新增 `REISSUE`.

- **快照定版次** (`snapshot_kinds`, 对所有站; 刮削时只要有网上快照, `engine._refresh_editions` 就不把旧 NFO `local_nfo` 交给版次判定), 依次:
  1. 来源自己标的 `edition` (非普通版直接用; 来源按文件实测片长挑中的普通版, `FILE_DURATION`, 直接定为普通版, 不再比片长).
  2. 标题标记 (`editions.marker_kind`); 蓝光标记只在商品页 (`dmm` / `wayback_dmm`) 上算.
  3. 详情页地址或 `external_id` 在 `/rental/` 下: 租赁版.
  4. 图片地址里的商品编号后缀 (`cid_edition_kind`; 再版后缀不在这一步判, `bod` 判蓝光).
  5. 「豪華版」「完全版」: 只有站间有的写有的没写才算特典版标记 (`deluxe_titles=False` 时不看).
  6. 再版要后缀加日期两样证据: DMM / r18dev 的商品图带再版后缀, 且它的日期比别的站或自己的配信日晚一年以上.
  7. 以上都没有标记的快照互相比: 三个以上有片长时, 偏离中位数超过 3 分钟、5%、10% 三者最大值的, 长的是特典版, 短的是分割版; 没标记的快照有三个以上且至少两个有实体日时, 实体发售日 (`release_physical`) 比最早实体日晚一年以上的是再版 (自己的配信日与最早实体日相差不到一年的除外; 配信日与没声明种类的 `release` 不参与比较).
  引擎推断出的版次不写回第一层快照, 只记进 `field_notes["edition_inferred"]`.
- **文件定版次** (`file_kind`): 文件名标记 (`-V` / `SP`) > 片长 (比普通版长 = 特典版, 短 = 分割版) > 分辨率 (原版是标清的年代 (≤2012) 文件 ≥1080p, 或文件 ≥4K 才算重制; 文件 <1080p 是原版). 判不准 (有重制快照、片长相同又拿不到分辨率) 时商品级字段按普通版取并在 `field_notes["edition"]` 记 `undecided`, 不自动选非普通版. 文件高度来自 `SearchQuery.file_height` (库里的 `video_height`).
- **取值**: 作品级字段 (简介、标签、演员、导演、系列) 跨版次取. 商品级字段 (标题、发售日、片长、片商、发行商、封面、剧照、预告; `engine.PRODUCT_FIELDS` 含标题) 只取与文件同版次的快照: 版次不同的快照并入 `ExecutionState.demoted_keys` (与「同作品不同商品」降级同一机制, 排到链尾), 别的都没有值才用; 跨版次兜底取来的标题去掉版次标记 (`strip_edition_markers`).
- **DMM 选商品**: `dmm.py::_selection_key` 改成「精确普通版 > 柜台分类」(原先分类在前, 通販的 `7gvg268so` 会压过配信普通版); 只剩带后缀的商品时按后缀给结果标上版次 (`_label_suffix_edition`). `_pick_by_duration` 未改动.

- **「特典版」标签 (不论哪个站)**: 标题 / 片长的取值来源快照被 `decide_edition` 判为特典版 (标题标记、商品编号后缀、片长) 就加标签 (`special_edition.has_special_edition(kinds=...)`), 不再只认 DMM / r18dev 自己标的版次.
- **重制版归入原系列**: 系列名含「リマスター」(`editions.is_remaster_series`, 如「AIリマスター（片商）」) 的快照给的系列不采用, 取链上原版给的系列; 只有重制版给了系列时留空. `field_notes["series"]` 记 `remaster_series_skipped:<快照键>`.
- **规则转人工的待审行 (没有旧 NFO 也建)**: `AggregateResult.rule_reviews` -> `ScrapeHandler._sync_rule_reviews` -> `Repository.sync_rule_reviews`. 两种: 发售日单一来源且与别处分歧 (同一口径超过 60 天或任一口径相差 365 天以上; 字段 release, 理由写取值站与每个对照站、差多少天), 版次待定 (字段 title, 理由与证据列出各来源的版次). 行是 `NfoFieldReview` `PENDING`, `nfo_value` 存另一来源的值 (供「选这个」), `online_value` 存当前取值, 理由以「规则: 发售日单一来源」/「规则: 版次待定」开头; 重刮只替换这类行, 不碰人工处理过的行 / 旧 NFO 判定行 / 被锁或范围外的字段; 这次不再成立的旧行撤掉.

## 版次待定 (fork)

文件片长与任一来源片长相差不超过 2 分钟或 2% 时, 版次就是那个来源的版次 (有普通版对得上取普通版; 与重制版片长相同仍按原判法). 旧 NFO 的快照不参与版次判定 (含版本归类、比对复核与影片页说明). 引擎没能按文件 (名字标记 / 实测片长) 定出版次、文件片长与网上每一个来源又都超出版次容差 (设置 `video_info.edition_tolerance_percent` / `edition_tolerance_minutes`, 默认 5% 与 3 分取较大者; 引擎判版次也用它) 的 (`edition_decision.conflicting_minutes`), 不自动下版本结论: 版本归类留空, 进「NFO 字段」版次待审, 理由写文件与各来源的片长; 商品级字段照引擎的取值; 文件与任何版本都对不上 (有非普通版商品可比) 的影片页另给说明. 片名锁住、标题已有待审或处理过的行、用户手动选过版本、已有待处理的「片长不符」审核时不建; 手动选版本时还在待审的版次行一并删掉. 重算把该新增的行列为 `edition_reviews`, 采用时建. 以前不带片长数字的这类旧待审行由重算采用时撤掉. 「分不出原版与重制版」照旧进待审.
