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

1. 有普通版严格吻合: 选它 (配信优先, 再取最接近的).
2. 否则内容不同的版次 (特典 / 分割) 里恰好一个版次严格吻合 (同一版次的配信与实体算一个): 选它, 在该版次里取最接近的; 多个不同版次同时严格吻合: 不换 (返回 `None`).
3. 没有任何严格吻合时回落到用户容差: 普通版在容差内选普通版; 否则唯一在容差内的内容不同版次; 多个同时在容差内不换.

分割版 a / b / c 片长相近时不会乱选: 它们是同一版次的不同分片, 只有文件片长落在某一片的严格窗口里才选, 并列时同样不选. `evidence_only` 的商品不参与. 普通版吻合时返回 kind 为普通版的结果 (不是 `None`), r18dev 借此换到带店铺前缀的配信普通行.

- **r18dev** (`R18Repository.get_detail(file_duration=..., year=...)`): 主行片长与文件对不上时在同号全部商品里按上述规则重选. 查询带严格的 `content_id` 正则过滤 (`cid_regex`), `ORDER BY` 带 `service_code` 使结果稳定; 给了年份时只留 ±1 年 (同号复用的老商品不会被选中). 重选包在 savepoint 里, 出错只记 warning、保持原主行, 后面的查询不受影响. 结果的 `edition` 是版次记录 (`EditionRef`), `edition_candidates` 是镜像里内容不同的其它商品.
- **DMM** (`crawlers/sites/dmm_editions.py::resolve_edition`, `DmmCrawler.fetch` 里只留一处调用): 先在搜索结果里找同号页 (至多 4 页, 有 hint 先过 `hint_conflict`); 通販伙伴按前缀 + 数字 + 后缀并经 `_same_film` 核对后合并. 找不到时用镜像给出的商品, 以选定页的 cid 为锚 (同版次的配信与实体都试, 至多 3 页, 片长吻合才采用). 只有镜像没配置或查询失败、且文件比标称片长长时才按选定页 cid 加 `v` / `ex` / `sp` 推导 (至多 3 页); 镜像明确查过而没有特典版商品时不再多请求. 选定的页面本身就是特典版时补上版次记录.
- 其它来源不带版次: 它们的片长与普通版相同, 不会被选为标题 / 片长的取值来源.

## 版次记录的去向

| 去向 | 内容 |
|---|---|
| 第一层来源快照 (`metadata.raw[site]`) | `edition` (`EditionRef`: 版次、商品编号、dvd_id、片长、判定依据) 与 `edition_candidates`; 首次重刮时快照多出这两个键, 哈希随之变一次 |
| 标签 | 标题或片长的取值来源选中特典版商品时, 聚合结果加「特典版」(`aggregate/special_edition.py`); 标签在 `data/genre_seed.json` 登记为固定类别 (`keep`), 类别收敛原样保留 |
| 第二层 (`identity_site_verdicts.edition`) | 一站的版次记录 (JSON); 该列在打开 `lineage.db` 时幂等追加 (`store._ensure_appended_columns`), 旧库只加一列. `product_key` 仍是商品键 (`1:sdde:733:v`) |
| 第二层 (`field_values.origin = file`) | 找不到商品时的片长, 见下 |
| 标签的约束 | 标签与别的标签一样受 `field_blacklist[tags]` 约束: 给出特典版的站不在标签字段链上时不加 |
| 查重 | 一边 NFO 带「特典版」标签、另一边是 Amane 重写的 NFO (旁边有 `.nfo.bak`) 且没有这个标签时, 两边都确定是不同的内容版次, 不算重复 (`organize/duplicates.py`). 只有一边能确定 (另一边是别的工具写的旧 NFO 或没有 NFO) 时判断不了, 走原规则. 流出 / 破解 / 无码的版本与水印不受影响 |

## 找不到商品的特典版

文件比标称片长长 (超出容差), 且没有来源给出片长吻合的特典版商品时, 看有没有特典版证据 (`aggregate/special_edition.py::unfound_special_edition`): 文件名里的特典标记, 旧 NFO 的标题带特典标记或其商品编号带 `v` / `ex` / `sp` 后缀, 镜像里确有这部片的特典版商品 (`edition_candidates`). 有证据时刮削处理器把片长写成文件实测分钟数, `field_sources.runtime` 记 `file_measured`, 第二层来源记 `file`, 依据 (`file_measured:<依据>`) 经 `AggregateResult.field_notes` 写进该字段的 steps (界面的合并对话框有对应文案); 因为标称与实际一致, 不再进「片长不符」待审, 并记一条警告. 只是更长、没有证据的照旧进待审. 这种情形不加「特典版」标签 (没有商品可指).

证据只看正常的来源快照: 旧 NFO 导入的、带降级 / 存疑 / 排除标记的、兜底来源的快照都不算; 镜像里的特典版候选要片长为空或与文件吻合; 身份存疑 (`held_sources` 非空或文件证据没有定论) 时不改片长. 片长核对在刮削写库之后、按最终取值做 (`check_durations`), 重刮前因旧的普通版标称片长留下的待审在这一轮结束时撤掉, 刮削途中不会另外出现新的.

## 对上游文件的改动

合并上游时留意这几处 (其余是新增文件):

| 文件 | 改动 |
|---|---|
| `crawlers/models.py` | `MediaMetadata` 加 `edition`、`edition_candidates` |
| `crawlers/r18dev/{models,mapper,repository}.py`、`crawlers/sites/r18dev.py` | `get_detail` 加 `file_duration` 参数与重选; 详情带出两个字段 |
| `crawlers/sites/dmm.py` | `fetch` 里一处 `resolve_edition(...)` 调用与 `_edition_hooks`; 版次逻辑全在新文件 `crawlers/sites/dmm_editions.py` |
| `aggregate/engine.py` | `aggregate()` 里 `_sanitize_aggregated_lists` 之前调 `apply_special_edition_tag` |
| `handlers/scrape.py` | `apply_witness_fallback` 之后调 `_apply_unfound_special_edition` |
| `aggregate/models.py` | `AggregateResult.field_notes` |
| `lineage/{store,recorder}.py` | 逐站结论追加 `edition` 列 (并发加列报 duplicate column 时当作已加上); `_origin_of` 认 `file_measured`, steps 取 `field_notes` |
| `crawlers/r18dev/{importer,repository}.py` | 补建索引改按 `pg_indexes` 里的表达式比对 (`index_signature`), 不依赖 PG 自动取的索引名 |
| `organize/duplicates.py` | `FileVersion.special_edition`、`amane_nfo`; `are_duplicates` 只在两边都确定版次不同时才先判不重复 |
| `data/genre_seed.json` | 加「特典版」一行 (种子条数测试同步 +1) |
| `web/src/components/metadata/{lineage-labels.ts,merge-dialog.tsx}`、两份 `lineage.json` 与 `metadata.json` | 来源 `file` 与 `file_measured` 的文案 |

## 已知边界

- 镜像里没有任何普通商品行的番号 (如 STARS-859), `get_detail` 找不到主行, 不重选.
- 短于普通版超出容差一律按分割版看待, 不再要求短于一半; 分割版只在文件片长吻合时才被选中.
- `ex` 类商品常只多 10 分钟左右, 在默认容差内时按「普通版吻合就不换」处理.
- 同一番号既有普通版文件、又有特典版文件时, 两份文件共用一个影片条目 (条目按番号 + variant 定): 条目里的标题 / 片长 / 标签取最近一次刮削的那份文件的版次, 另一份文件重刮时会换回去. 要分开管理需用 variant 区分.
- DMM 搜索没有任何同号结果 (search miss) 时提前返回, 不跑版次兜底 (没有选定页可作锚).
- 配信普通版片长不符、而实体普通版吻合时, 会换到实体行 (内容相同的包装版, 不加特典版标签).
- B 类另号只有演员交集、整题相似度与片长三条都满足才确认; 缺演员资料时一律只作证据.
