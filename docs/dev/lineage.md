# 第二层: 来源追溯 (lineage)

第二层是「项目处理的结果」: 一个库值来自哪个站、那个站当时被判成什么、用的哪一份快照、判定依据是什么. 第一层 (站点原始数据) 在 `metadata.raw` 的快照里, 第三层 (成果) 是写进 Emby 的 NFO 与图片; 三层的划分见项目的「数据三层」约定.

## 存储

独立 SQLite `lineage.db` (数据目录下, 与 `llm_rulings.db` 同类): 只追加, 不经 Alembic, 「数据」页归「受保护」, 会话级单连接 (`lineage.store.LineageStore`), 惰性建连. 主库只多一列 `metadata.lineage_judgment_id` (指向当前判定的指针).

| 表 | 一行是 | 主要列 |
|---|---|---|
| `identity_judgments` | 一部片的一次判定 (刮削 / 窄化 / 用户点选) | 文件时长与容差、文件证据结论 (`witness_*`)、主群 `main_sites`、`settled`、`review_id` |
| `identity_site_verdicts` | 一次判定里一个站的结论 (用户点的「是网上那部」也记在这里, 不另加列) | `site_key`、`payload_sha256`、`verdict` (accepted / excluded / held / disputed / demoted / released / stale / failed)、`duration_relation`、`dimensions`、`basis`、`product_key`、`edition` (特典版等版次记录, 见 [fork-special-edition.md](fork-special-edition.md)) |
| `field_values` | 一次写库里一部片一个字段的一个值 (列表字段逐项一行, 按站的字典每站 / 每个地址一行) | `field`、`item_index`、`item_group`、`value`、`value_hash`、`origin` (site / manual / legacy_nfo / derived / unsourced / file)、`source_key`、`payload_sha256`、`steps`、`locked` |
| `field_disagreements` | 字段分歧清单 (只记录, 不改值) | `field`、`chosen_source`、`majority`、`values_by_site` |

**写入顺序**: 第一层 (来源库 `sources.db`: 刮削真请求到的快照、页面、失败尝试, `SourcesStore.record_observations`; 哈希口径 `raw_archive.payload_sha256` 去掉顶层 `_` 标记键, 第二层引用它; 影片与演员刮削 (`subject_kind = movie / actor`) 都写; 图片下载另记 `resource_fetches`) → 第二层 (`LineageStore.record_judgment`, 一个事务) → 主库指针. 第二层写失败只记 error, 不挡刮削、不更新指针, 自检会把这部片列为「库值无来源记录」. 演员刮削每站取到就写第一层; 被打断后接着跑的任务 (任务号不变) 沿用自己已写的快照与「没有」.

**复用快照的哈希** (`lineage/first_layer.py`): 第二层记第一层原来那一份的哈希. 复用库里快照再写 `raw` 时会多出后加的空字段, 聚合也可能改写标题与占位演员名; 现算的哈希第一层没有时, 按去空值后的内容认出原来那一行 (标题 / 演员名单只在详情页网址一致且其余相同时忽略). 现算的哈希第一层有就照记. 认不出的站刮削时记 warning. 取值行的哈希第一层没有、按内容也对不上的 (沿用下来的旧哈希), 按值在该站快照里找, 当前的先; 找不到的保持原样, 自检列出. 现行记录里还能改记的片, 离线重算记为 `differs`, 采用时改记. 只差 `same_number_check` 记号不算新快照.

离线重算 (用来源库快照按当前规则重算并与库里比对, 只写本层的 `recompute_runs` / `recompute_results`) 见 [recompute.md](recompute.md).

## 通用只追加底座

所有第二层的表 (含和谐词线程的 `unmask_decisions`) 都用 `amane.lineage.append_only` 建表和写入, 公共列由底座填: `created_at` / `superseded_at` / `superseded_by` / `code_version` / `source` / `decided_by` / `note`. 用法与列含义见该模块的 docstring. 取代规则: 带 `key` 追加时, 同键旧行的 `superseded_at` 置为现在, `superseded_by` 填新行 id (值变空时填 0); 一批行用 `append_rows`, 旧行指向这批里同键的第一行. 读取: `current_rows` (只含当前有效) / `history_rows` (含已被取代).

还没做的 (2026-12-11 列的):

- `unmask_decisions` 与 `unmask_records` 改用底座 helper 并迁进 `lineage.db` (统一格式; `unmask_records` 里的 `record_code_version` 一并改用 `build_info.code_version()`).
- `llm_rulings.db` 的 `rulings` 表原样搬进 `lineage.db` (补通用列 `source` / `reason`); 搬完后 `identity_site_verdicts.ruling_id` 才能填 (现在大模型裁决记在 `llm_rulings.db`, 两库之间没有稳定的外键, 所以这一列本期留空).
- 用户的选择只从一处读: 现在刮削读 `identity_reviews.resolution`, 第二层 `decided_by=user` 的判定是同一刻写的留痕; 要合成一处 (刮削改读第二层的用户判定、`resolution` 变成它的投影) 需要先迁移存量待审, 留到下一期.
- 重读 `prior` 与 `upsert` 放进同一个事务: 本期没做. 放行标记的带过 (`_carry_released`) 要对新旧 raw 做比对 (`released_status`), 是纯函数但要在 `upsert_metadata` 的写锁内回调, 而 `upsert_metadata` 有大量调用者, 改它的合并路径风险大; 现在把读 prior 挪到写库前一刻, 窗口从「整个翻译 / 下载图片」缩到毫秒级.
- lineage 写入量只增不减, 现在还没有归档或压缩 (可以考虑: 被取代超过 N 个月的行转存压缩文件、逐站结论只留变化行).
- 切换到正式版的脚本提示 (脚本在 amane 仓库之外).
- 用户文档 (使用说明里的「来源追溯」「字段来源」「换源」).
- 文件出处证据 (用户 12-11 预告: 以后接入视频下载来源 (论坛), 那里一般有视频名称等信息): 作为「用户文件这边的证据」接入 `FileWitness` (新视图种类, 如 `download_source`), 参与 `duration_screen` / `compare_views` 的吻合组; 第二层里记成独立的来源类别 (`origin='file_provenance'`, `source_key` 为出处站键), 帖子快照同样按 `payload_sha256` 归第一层. 接口不用改表结构.
- 文件时长对不上任何站时的细分 (用户 12-11): **已做 (本 PR)**. `parsing.explain_duration_gap`: `sync_duration_review` 写「片长不符」待审时, 取库里当前有效的站快照 (`current_sources`, 再去掉旧 NFO、降级与存疑的站: 旧 NFO 不是站; 降级站是另一个商品, 存疑站片长不可靠) 的标称片长; 每个给了片长的站都「差一点」(超出片长核对容差、没到 `is_far_duration`, 即 `FileDuration.far_from` 的口径) 且方向一致时, 在待审的 `differences` 里追加一项 `context` 条目 `{context: duration_gap, kind: likely_extra | likely_trimmed, minutes}` (`minutes` 取各站差距最小值 (取整后为 0 就不出说明, 界面写「至少 N 分钟」): 是「不论以哪个站为准至少差这么多」的下限, 不被离群站拉扯); 有站已吻合 / 已 FAR / 方向不一致 / 没有站给片长就不加. `context` 条目不进接口的差异列表, 接口另给 `duration_gap`, 前端待审卡片显示「文件比各站标称长 (短) 至少 N 分钟, 可能含预告或特典 (被剪短)」. 阈值全部复用片长核对容差, 没有新配置、没有迁移. 只用于展示: 不改任何判定; 待确认的待审在说明变了时刷新, 人工确认过的不因说明变化退回待审; 只有说明变了时就地更新 `differences`, 不动状态、请求分组与更新时间.
- 降级站海报兜底: **已做 (本 PR)**. 非降级站有封面时 `poster_urls` 仍留空靠物化裁切, 引擎把降级站的海报记进 `AggregatedMetadata.poster_fallback` (地址 -> 来源站键, 不进 `item_sources`); `materialize_images(fallback_poster_urls=…)` 在海报下载开着、裁切成功就不用, 海报仍为空 (裁切失败 / 关了 `crop_poster` / 类型不裁切) 时把它们当最后候选 (下载失败也保留地址); 整个物化没做成时 `ScrapeHandler` 同样退到它. 没开海报下载时原样给地址、不下载. 真用上的地址由 `_note_fallback_posters` 补记进 `item_sources["poster_urls"]`, 第二层照常记来源站 (不会落成 unsourced), `steps` 记 `demoted_fallback`.

## 写库守卫与契约测试

`Metadata` 的值列只能在 `lineage.guard.lineage_write(origin)` 范围里被改 (仓库层写值的函数用 `@lineage_entry(origin)` 声明). 守卫监听 ORM 的 `before_insert` / `before_update` 和经 ORM 会话执行的核心 `update(Metadata)` 语句: 范围里的改动在范围结束时写成 `field_values` 记录 (刮削自己写完整记录, 用 `manual_record=True`); 不在任何范围里的改动是违规, 测试里直接抛 `LineageViolation`, 运行时记 warning. `lineage.fields` 登记每个值列 (`RECORDED`) 或豁免理由 (`EXEMPT`), 契约测试枚举 `Metadata` 全部列与登记逐一核对: **新增值列没有登记, CI 就不过**.

## 用户的选择与换源

- 身份待审上点「是网上那部」「撤销」(接口还接受 `nfo`「是旧 NFO 那部」, 界面不提供, 只记录这次选择): 同一刻写 `identity_reviews.resolution` (刮削读它) 和第二层一条 `decided_by=user` 的判定 (`LineageStore.record_user_decision`, 逐站结论沿用 (判定记录里 `cached` 如实记缓存复用, `snapshot_task_id` 沿用上一条判定里同一份内容记的任务, `main_sites` 记引擎认定的主群)、点击放行的站记 `released`, 撤销还原成 `excluded`), 然后自动排一次缓存重刮 (只刮削, 不落盘、不整理; 带 `no_organize`: 库开了自动整理也不链整理, 来源追溯的一键重刮同样带它; 复用库里快照与翻译缓存). 刮削读的是快照上的放行记录, 第二层这条是点击的留痕; 两边在同一个入口里写, 之后的刮削会写出新的判定取代它. 第二层的 `decided_by` 由服务端按请求头判定 (见 [data-model.md](data-model.md)「记录是谁改的」), 请求体里的 `decided_by` 不采用. `rejudge` (只放行整理过的旧 NFO 审核转回待确认) 记 `user_rejudge`, 同样排一次缓存重刮.
- 刮削写库前重读库里这部片 (`prior`), 其间用户的放行点击不会被开头读到的旧值冲掉.
- 详情页「字段来源」: 锁定值的来源站被判成另一部时给红色提示和「改用 X 站」按钮 (也可直接解锁); 字段分歧 (多个独立站点组与取值站不一致) 给黄色卡片和一键换源 (`POST /api/lineage/movie/{id}/choose-source`: 取该站快照里的值写入, `field_sources` 记这个站, 第二层记 `decided_by=user`、`steps=["user_chose_source"]`). 被排除 / 定不下 / 存疑 / 旧数据的站不能当来源.
- 其它入口的轻量记录: 手改 (`update_metadata`, MANUAL) 与分类批量改名 / 去掉 (`facet_rename` / `facet_delete`) 记 `decided_by=user`、`origin`、改前值 (`field_values.before_value`) 和新值; 规则批量应用 (`facet_rewrite`) 记 `decided_by=system` 加改前值. `settings_fingerprint` 取判定时刮削设置的指纹 (`recorder.settings_fingerprint`). `ruling_id` 见上一节后续项.

## 来源追溯

- `POST /api/lineage/trace`: 条件可组合 (番号、字段、来源类别、来源站、来源站判定、与文件时长的关系、快照哈希、时间段、商品编号不一致、曾经受影响、锁定值来源有问题); `selfcheck` 为真时做自检.
- `POST /api/lineage/rescrape`: 对选中的片排刮削任务, `ScrapePayload.fresh_sites` 里的站不复用库里快照、强制重新请求, 同时记入 `only_sites`: 其余站只用库里的快照 (不为没有快照的站发请求); 不落盘、不整理.
- **译文记录 `translation_records`** (只追加, 取代键 `(number, variant, field)`, 与 `field_values` 一致): 刮削里每次翻译 (标题 / 简介 / 标签; 演员简介不记) 记原文、译文、模型、是否命中缓存、重试策略, 来自 `llm/translation_log.py` 的事件; 缓存严格按同模型命中, 换模型会重新翻译. `field_values` 的 steps 里含 `translated:<模型>`. 存量由 `LINEAGE_BACKFILL` 按译文缓存精确匹配补记 (`source=backfill`), 同任务也给按组字段来源行补快照哈希; 只有补哈希这一步记 `lineage_repairs` (只追加的修复日志, 一行一次修复), 译文补记靠 `source=backfill` 与 `cache_hit=1` 区分, 不记修复日志. 补记按页一个事务提交, 同一个输出对应多条缓存行时优先取刮削来历里记的翻译模型那条.
- **补抓某个站没拿到的片**: `GET /api/lineage/site-gaps?site=javdb[&states=failed&states=missing&states=circuit_skipped][&limit=]` 只读, 列出这个站在路由内、这次没拿到新数据的影片 (`lineage/site_gaps.py`). 依据: ① 库里 `Metadata.raw`: 没有该站快照 -> `missing`; 快照带失败类 `_stale` (`login_required` / `cloudflare_challenge` / `timeout` ...) -> `failed` (`reason` 即原因), `not_in_route` / `not_fetched` -> `missing`; 「番号前缀不符」「同号分不清」「线索对不上」「没找到旧 NFO」是确定结论, 不算; ② 第二层当前判定里该站逐站结论为 `failed` 的补进来 (`source=lineage`); ③ 第二层当前判定里逐站结论为 `skipped` 且 `basis` 为 `circuit_open` / `account_suspended` / `budget_exhausted` 的 (上次刮削因站点登录失效熔断、账号停用或请求预算用尽被跳过, 没发请求; 按需站没触发 `on_demand_not_triggered` 也是 `skipped`, 但不算缺口) 单列 `circuit_skipped`, 补抓成功后新判定取代旧的, 状态自然消失. `POST /api/lineage/site-gaps/rescrape` (`{site, states?, numbers?, limit?}`; `states` 默认补 `failed` 与 `circuit_skipped`, `missing` 要显式传 —— 它包含「站里本来就没有这部片」的情况, 全补会白白请求一批永远没有结果的片) 对清单里的片排刮削, 带 `ScrapePayload.only_sites=[site]` 与 `fresh_sites=[site]`, 不落盘、不整理. **现有 `use_cache=["metadata","trans"]` 不是「只补这个站」**: 它复用有效快照, 但失败快照在冷却期内 (`login_required` 等 24 小时) 不再请求, 没有快照的其它站仍会请求; 所以新增 `only_sites`: 只有这些站发请求 (`fresh_sites` 绕过冷却), 其余站只用库里的快照 (`aggregate.cache_only_sites`, 没有快照的不请求也不记失败), 兜底来源不请求. 没发请求的站 (只补抓别的站 / 登录熔断跳过) 的库内快照与 `_stale` 的原因和时间原样保留 (`StalePlan.frozen_sites`; 本次的 `_identity` 等照常叠加), 不记失败, 第二层逐站结论也不记 `failed`. 站点登录失效熔断期间该接口返回 409 (先更新 Cookie 或手动重试). 用法: 先 `site-gaps` 看清单与原因, 登录类失败先修好 Cookie, 再 `site-gaps/rescrape` (大批量用 `limit` 分批, 请求仍受该站限速与并发上限约束).
- `GET /api/lineage/movie/{metadata_id}`: 影片详情「字段来源」面板.
- 界面: 「数据」页的「来源追溯」分页 (`/data?tab=lineage`) 与影片详情的「字段来源」面板.
- 商品编号规则 (`lineage.product`): 从 DMM 一系的来源网址和图片网址里取 cid, 拆成「厂牌前缀数字 + 字母 + 数字 + 后缀」, 数字按整数比, 前缀数字或后缀不同算不同商品.

**来源怎么记** (第 1 轮修补): 引擎取值时逐项记下列表字段每一项来自哪个站 (`AggregatedMetadata.item_sources`: 图片 / 预告逐个地址, 演员逐个人名), 物化 (裁切海报) 产生的本地地址记在 `item_origins` (本地地址 -> 原网址), 第二层直接用, 不事后按值反推; 没有逐项记录的项 (标签翻译后、库里保留的旧值) 才在快照里按值找支持它的站 (字段取自网上的站时旧 NFO 不算支持者, 找不到就记字段来源站并标 `processed`), 先找没被禁用的站, 找不到再找被禁用的站——值万一进了库, 记到那个站名下并标 `barred:<状态>`, `trace(verdicts=["excluded"])` 就查得出来. 降级站的商品图片 / 预告只在别的站都没有值时才兜底 (`_assemble_url_fields`, 段间调用同样传 `demoted`).

**海报与降级站**: 别的站有封面却没有海报时, 海报留空 (物化时从封面裁切), 不先拿降级站 (另一个商品) 的海报; 裁切没成功或关了 `crop_poster` 时降级站海报是最后候选 (`poster_fallback`); 别的站海报和封面都没有时直接轮到降级站. 裁切出的本地地址在第二层记原网址和封面所在的站 (`MaterializedImages.origins`).

**图片来源取舍** (`media/cover_ratio.py`, 接线在 `media/pipeline.py::materialize_images(ratio_gate=…)`): 排在 DMM 前面的来源, 封面 (`thumb_urls`) 与来源海报 (`poster_urls`, 不裁切才用) 的宽高比要与 DMM 同种图一致才采用. 判定发生在下载候选的过程里 (候选本来就要下载, 下完量尺寸), 只在 `verify_cover` 生效、且该类图开着下载时跑; 没开封面下载、只为裁切海报临时下载封面时不判比例; 海报只在确定不裁切之后判 (会裁切的不判、不读参照图): 从前面挑出的那张起判, 合格就保留, 不合格只往后找 (开着裁切时后面的还要够高), 都找不到才裁切.

- DMM 的认法: 站键是 `dmm`, 或网址在 `dmm_cdn` 的图床上 (存档站与 r18.dev 给出的 DMM 图床地址同样算). 候选自己是 DMM 直接采用.
- 参照图: 候选表里按序第一张读得出尺寸、高度不低于 `MIN_REFERENCE_HEIGHT` 的 DMM 图 (DMM 的 ps 小图是它自己的裁法, 不作参照); 先量资源库里已有的本地文件, 没有再 `WebClient.peek_bytes` 只读文件头 (Range 请求, 走现有限速 / 闸门 / 证书 / 出站检查, 网络问题重读一次, 终址是占位图当读不到). 候选与参照的相对差在 `cover_ratio_tolerance` (封面) / `poster_ratio_tolerance` (海报) 内才采用; 没有可用参照时封面与夹页标准范围比, 海报与 `poster_ratio` 加海报容差比. 候选自己读不出尺寸不采用; 参照碰上网络问题时无从判断, 候选照原顺序采用.
- 被拒的候选排在后续回退之后; 合格候选都下不到才轮到被拒的 (开着裁切的海报改从封面裁). 本轮下载失败的地址不再请求; 缓存命中的图仍按 `recheck_hours` 到期才发 HEAD 复核. 本地那份是占位图时不拿来量尺寸.
- 读文件头记进第一层: `resource_fetches` 一行 `method = PEEK`、`kind = size_probe` (宽高、状态码、终址在 `detail`), 逻辑键 `(url, method)` 里它自成一组, 不取代同网址的 GET / HEAD 行.
- 留痕 (按最终用上的那张写, 走了裁切或别的来源就不写) 进该字段每一行的 `steps` (`AggregateResult.field_notes`; 字段被锁定时不并入): `ratio_gate:used:<站>:<依据>:<宽x高>:<网址短哈希>` 与被换掉的 `ratio_gate:rejected:<站>:<原因>:<宽x高>:vs:<对照站>:<宽x高>:<网址短哈希>`. 依据: `dmm_ratio_match` / `standard_match` / `is_dmm` / `size_unavailable` / `used_rejected_fallback`; 原因: `ratio_mismatch` / `size_unknown` / `no_dmm_compare_standard_fail` / `dmm_size_unknown_standard_fail` / `dmm_ref_too_small_standard_fail`. 按 `steps LIKE 'ratio_gate:%'` 统计; 没被拒且用的是 DMM 时不写.

**封面横竖** (`media/cover_orient.py`): 宽高比 <0.9 竖、>1.1 横、之间方. fanart 主选 (`thumb_urls[0]`) 应是横图: `_acquire_cover` 没有封套扫描图时退到只有正面的竖图排最前, 物化末尾 (`pipeline._materialize_images`) 用资源缓存里已有的尺寸 (不联网) 把横图提到最前, 竖图不删. 横图分两档: DVD 封套比例 (宽高比 1.3~1.61, 本 fork 定) 排在 16:9 这类更宽的前面, 同档保持站点顺序; 首张比 DVD 封套宽而后面有 DVD 封套时同样换成它 (重审只在主选是竖图时调整, 不做这一步); 两档之间的替换只在验封面时做 (没有封套的类型与关了 `verify_cover` 的照旧首张即用); 挑图之前, 高清图床 (`HD_HOSTS`: DMM 的 aws、DUGA) 上长边大于同档 DMM 普通图 (pics)、且不小于同档原来排第一那张的候选排到同一档最前 (`hd_first`, 封套与海报同; 换上的图不能比现在用的小; 不论原来第一张来自哪个站), 现用的是标准 DVD 封套 (宽高比相差不超过 `cover_ratio_tolerance`) 时, 高清图的正面 (右侧, 宽为高的 `poster_ratio` 倍) 要与它是同一幅画才换 (fork, `duga_cover.same_front`: 高清的那张有时只有封底或是另一幅封面); 现用的不是标准封套时照旧只比尺寸. DVD 封套优先于配信版 (fork): 排完后首张是 DMM 配信版封套 (`/digital/`) 而同档的 DMM DVD 封套 (`/mono/`) 正面都与它不是同一幅画时, 把最大的 DVD 封套 (一样大时高清的在前) 提到最前, 有一张正面相同就不动. 现用封面与新挑出的是同一画面 (宽高比相近且 `same_front`; 背面打码、角标的差别不算)、新的又不明显更大 (`clearly_larger` 为假) 时留用现用那张, 只换网址没有意义 (fork; 现用网址掉出封面 / DUGA / 版次官网候选时, 本地文件还在的照样按这条留用, 不再请求那个网址; 带水印的和降级站的不留). 高清图床的候选 (现用是配信版时连同 DMM DVD 商品图) 是否做过这道取舍记在 `hd_cover_checks`, 没做过的 `lineage/image_drift.py` 算作封面差异 (离线采用后只重做图片); 记录的摘要含规则版本 (`HD_COMPARE_VERSION`)、高清图与 DMM DVD 商品图候选, 任一变了就重比; 缓存里就能断定不会换的不算 (`cover_orient.settled_hd_covers`: 不比同档 DMM 普通图大的、与现用同一画面又不明显更大的); 物化记录的输入与结果都对得上时只报封面这一项. 一时没下到的不算做过 (作参照的 DMM 普通图没下到、要与 DVD 封套比时配信版首张与普通尺寸的 DVD 封套没下到也一样), 档之间不变, 只有 16:9 是高清时仍用 DVD 封套 (开关 `HD_BEATS_DVD_TIER`); 比例被换掉的 (`RatioTrace.rejected_urls`)、降级站 (`RatioGate.demoted_sites`, 另一个商品) 和带水印的图只在没有别的横图时才提; mgstage 宣传横幅 (`is_promo_banner`: `image.mgstage.com`、路径含 `/pb_e_`、正好 840x472, 是片商标志加小封面拼成的图) 不当封套: 不提前; 首张触发重排 (首张是横幅、竖图或更宽的图) 时从封套候选里去掉, 只剩它时封套留空, 首张本来合用时后面的横幅仍留在列表里 (不影响封面); 只在已进候选表的图之间重排, 禁用站的取舍 (`_assemble_url_fields`) 先于它, 有横图时海报的取舍不受影响. 竖图一律不当封套 (`cover_orient.arrange_cover`): 一张横图都没有时竖图、缓存里认出的占位图和取过而判定不采用或来源已没有的图 (带水印的 javdb 图等, `ResourceStore.not_adopted`, fork) 退出 `thumb_urls` (方图与其余取不到尺寸的, 含一时没下到的, 照旧留着), 什么都不剩就按缺封套处理 (`cover_missing`, 走封面兜底回合, 完整度记缺); 海报取封套与海报候选里像素最多的竖图, 长边不到 `PORTRAIT_MIN_LONG_SIDE` (800, 本 fork 定) 的不用; 有横图的片海报挑选规则不变, 不套这个门槛. 一张横版封套候选都没有、或首张比 DVD 封套宽 (16:9 排在 DVD 封套后面) 时 (fork, `cover_orient.sample_jacket`): DMM 剧照首张是 DVD 封套比例、正面与本片某张竖版封面是同一幅画的, 当封套用 (DMM 有些片的 `pl` 图只有正面, 完整封套在 jp-1; 它的来源记进 `item_sources`, 借到后照常再比版次官网与 DUGA 的大图; 正面相关系数 0.8~0.9 没认出来的在 `steps` 记一笔 `cover_orient:sample_jacket:near:*`); 已有数据由规则 `sample-picture-jacket` 挑出, 重算按缓存判定后只重做图片. `cached_sizes` 给的是超分之前的尺寸. 重审的提前 (`plan_cover_lift`) 同口径, 从第二层 `field_values` 读: `thumb_urls` 行的 `steps` 含 `demoted_fallback` / `barred:*` 或 `ratio_gate:rejected:…:<短哈希>` 的、以及没有第二层记录的网址都不提, 读不到第二层就不提前. 手动裁海报 (`crop_source`) 从当前海报资源 meta 的裁切来源 `src` 裁, 没有就取第一张竖图, 再没有才用 `thumb_urls[0]`; 低清核对同时查 fanart 主选和海报的裁切来源图. 留痕 `cover_orient:lifted:<站>:<宽x高>:over:<宽x高>:<短哈希>` 进 `thumb_urls` 的 `steps`. 封面核对 (`handlers/cover_review`) 与重审 (`reviews/rejudge/image`) 只拿同类图比距离, 同类的别站封面不够 (没有) 就不报; 重审还能按新规则调主选, 见 [review-rejudge.md](review-rejudge.md). **竖图兜底** (清单 A-10): 一张横版 / 方形封套都没拿到时, 最后用首张海报那张大竖图当封套 (`usable_portrait`, 小图、水印图、占位图不用); `cover_missing` 仍为真, 兜底回合照样找横版; 现有横版封套不会因这次下不到而退回竖图 (`scrape_keep`). 存量由登记 `b0102-portrait-cover` 重做图片.

**封面比对与水印** (`media/cover_watermark.py`): 封面差异比对 (`media/cover_hash.py`) 不改, 不截取中间半张 (那不是正规的比法; 试过统一宽高比与中间半张, 都没有采用). 水印不进比较: 同一张图带水印与不带水印的哈希距离是 0. javdb 的图 (`jdbstatic.com`, 封面与剧照) 下载时不用对照图核水印字样 (`stamp_score`: 模板 `amane/data/javdb_watermark.png` 去低频后的归一化相关, `STAMP_SCORE_MIN` 有实测依据), 带水印或判断不了的不采用, 存量行第一次命中缓存时核一次 (结果记 `meta["stamp"]`, 带水印的改记进 `meta["placeholder"]` 当作没有, 完整度同样不认), 带水印不采用的剧照从剧照分组里去掉 (`stills_round.drop_stamped`) 且不算整站已下架 (`resource_store.ResourceStore.acquire`, `stills_round`). javdb 封面另当带水印候选: 下载挑选之前排在干净候选后面 (`clean_first`; 干净的都下不到才轮到它; 提前横图也不提它; 留痕 `cover_watermark:deferred:<站>:<短哈希>`); 本地图是它的副本 (整张与水印带都一样, `is_watermarked_copy`; 注意这等于静默换图: 整理时会把本地图换成干净图, 待审里看不到, 留的是结案原因 `WATERMARKED_LOCAL_NOTE`) 而且水印得到同构图干净图对照确认 (`has_watermark`; 已缓存的 javdb 封面只有约三分之一有水印) 时, LOCAL_DIFFERS 视为整理会换成干净图, 不出待审 (旧待审带原因结案).

**DUGA 大封面** (`media/duga_cover.py`, 接在 `pipeline._materialize_images` 挑出封面之后): 同一张封面 DUGA 有更大的 (宽高都至少 `MIN_GAIN` 倍) 就换上, 来源标签 `duga`, 不混进 DMM. 地址取自库里的 avbase 快照与合集识别补查存下的作品 (`compilation/covers.py::stored_covers`), 放在 `AggregatedMetadata.duga_covers`, 不进 `thumb_urls` 候选. DUGA 的商品编号对不出番号, 且它会盖掉或改掉片名里的字, 所以不凭编号认: `worst_block_diff` 先对齐两张图再逐小块比 (明暗与两个色度), 最不像的一块超过 `MAX_BLOCK_DIFF` 就不用, 拿不准的也留用原图; 改这个值之前须用真实封面重新测量. 换图不影响海报的取舍 (仍按原封面的尺寸判), 要从封面裁海报时从大图裁. 用户锁定的封面不换. 留痕 `duga_cover:used|rejected:…` 进 `thumb_urls` 的 `steps`. 宽高比不同的也不用. 封面核对与重审认主选时看被换下的原封面 (`cover_identity`): DUGA 的网址认不出番号. 已有的影片: 有 DUGA 封面、还没拿它与现在的封面候选比过的 (`duga_cover_checks` 记最近一次比对的输入), `lineage/image_drift.py` 算作图片差异, 离线采用后只重做图片; 一时没下到的不算比过. (fork) 只是比对规则版本 (`COMPARE_VERSION`) 变了时, 只有结论可能随规则改变的旧记录 (换上了、不是同一张、宽高比不同、读不出没比成, 或现行封面行里一条比对留痕都没有) 重比; 「不够大」「取不到」的照认旧记录. `duga` 与 `dmm_probed` 没有快照, 第二层照逐项记录的来源写 (`recorder.py::SOURCES_WITHOUT_SNAPSHOT`). 较大那张宽过 1200 时比对前先缩到宽 1000 (`compare_covers`): 对齐的仿射变换不抗锯齿, 三千多宽的原图会被误判成改过字.

**版次官网封面** (`AggregatedMetadata.edition_covers`): 只因版次与文件不同而降级的片商官网快照 (`engine.EDITION_COVER_SITES`: `studio_official` 的站去掉 MGStage) 的封面, 身份排除 / 搁置 / 存疑 / 图片禁用 / 另一件商品、另一版重制的不收 (`_collect_edition_covers`, 只看本次聚合用到的快照, 联网与离线一致). 它们不进 `thumb_urls` 候选, 物化时用与 DUGA 相同的条件与比对换图: 先官网后 DUGA (换上官网图后 DUGA 要更大才再换), 来源记那个站, 留痕 `edition_cover:used|rejected|retry:…`. 换上后要用来源海报、而它比同一快照的官网海报 (`edition_posters`) 明显小且比例相近时改用官网海报; 要裁的照常从大封面裁. 锁定的封面 / 海报不动. 存量与 DUGA 同一套比对记录 (`covers_digest` 带上版次封面; 没有版次封面时摘要与以前相同).

**DMM 图床直取** (`media/dmm_dvd_cover.py`, 接在 `handlers/scrape` 物化图片之前): DMM 搜不到 (已不上架) 的片图床上常还留着商品图, 候选里没有这部片这个版次的 DMM 图床封面时按图床规则拼 DVD 封面地址探测 (`pics.dmm.co.jp/mono/movie/adult/<cid>/<cid>pl.jpg` 与高清副本). DVD cid = 店铺前缀 + 字母前缀 + 数字补零到 3 位 + 版次后缀 (`1sdde733` 普通版, `1sdde733v` 特典版). cid 必须有依据, 不凭番号猜, 依据只取没被身份排除 / 搁置 / 降级、没带 `_stale` / `_identity` 的来源 (`current_sources`), DMM 自己被排除或搁置时不探测: ① 别的站给的这部片的商品编号 (r18dev 的 `1sdde00733v`、第一层快照里版次的商品编号与候选、这些来源的外部 ID、别站引用的 DMM 图床地址), 取店铺前缀与字母前缀, 基础 `product_cid`; ② 库里同厂牌其他片已用的 DMM 图床 cid (`list_dmm_cover_urls_by_maker`) 的店铺前缀与补零宽度, 基础 `maker_prefix`, 同一个字母前缀出现多个店铺前缀 (SKSK、NSPS、BUG 都混着) 时只在某个店铺前缀占 80% 以上且样本不少于 2 个才用, 否则不猜. 两者都没有就不拼. 探测用 HEAD (跟随跳转): 状态 200、终址不是占位图 (`now_printing`)、长度不小于 2 万字节才算在; 应答没带长度时用 Range 取开头几个字节, 要是 JPEG 才算在; 只有明确的 404 / 410、占位图、长度太小才算「图不在了」, 网络问题 / 5xx / 限速不算. 版次: 取各来源自己标的版次的商品编号后缀 (特典版 `v`), 各来源标的不一致就不探测; 都没标版次的可以按普通版拼, 但只放候选末尾兜底, 且不能自证; 标了版次的拼同版次的, 放到封面候选最前. 采用时来源标签 `dmm_probed` (不带冒号: `site_group` 把 `dmm:xxx` 归进 dmm / r18dev 组, 这个标签自成一组, 多数表决不算 DMM 一票; `cover_ratio.is_dmm` 按网址认 DMM 图, 照常算 DMM 的图), 第二层留痕 `dmm_dvd_cover:probed:<cid>:<依据>:<依据 cid>:<verified|unverified>`; 封面字段锁着时不动. 结果记在数据目录的 `dmm_dvd_cover.json` (按番号与版次; 找到的 30 天内直接复用, 没找到的 7 天), 过期后重探: 明确不在才丢掉, 网络问题沿用上次的结果、不写缓存 (403 也当网络问题: 限速 / 封禁不能说明图不在); 缓存键含依据 cid 的摘要, 依据变了就重探; 缓存文件读不出 (ValueError) 时记 warning, 把坏文件改名 `.bad` 留底. 封面核对 (`handlers/cover_review`): 主选是影片这个版次的 DMM 商品图 (`names_edition_product`: `1sdde733v` 对特典版 SDDE-733) 也自证身份, 不出「各站封面差别太大」/「与已有本地图片不同」; 但依据是同厂牌规律 (`maker_prefix`) 或版次没标的探测封面 (留痕 `unverified`, 刮削处理器把它的 cid 传给 `check_covers` 的 `unverified_cids`) 不能自证, 照常与别站的图比对, 拼错了会出待审; 待审候选里这张主选带 `unverified` 标记, 封面重审 (`reviews/rejudge/image`: 主选自证与提前横图) 见到标记也不自证. 版次未知时带后缀的商品图仍不算自证. 普通版与特典版封面是两张不同的图 (SDDE-733 与 SDDE-733-V 距离 8, 版式相同、内容不同), 所以不能拿普通版的图当特典版的封面.

**点选不排整理**: 身份待审上的「是网上那部」只回答「这是哪部片」, 不排整理 (整理只由用户本人发起, 而且整理可能先于自动重刮执行、写出旧值), 返回 `organize_ready` 让界面提示「已确认, 可以去整理」; 只有「只放行整理」(含片长不符) 是用户明确点的整理, 仍按库的自动整理设置排.

**禁用与存疑**: `BARRED_STATES` / `BARRED_VERDICTS` 只有 `excluded`、`held`; 存疑 (`disputed`) 站照常供值, 只记录并给一键换源 (choose-source 可选存疑站), 追溯里「存疑」是单独的预设条件. 一键重刮只取被禁用与存疑的站 (`SUSPECT_VERDICTS`), 不关正常站的缓存.

**自检** (`lineage.trace.selfcheck`): 列出没有判定记录 / 指针不是当前判定 / 某字段库里有值却没有来源记录 / 记录里的值与库里对不上 / 值来自被排除、定不下、存疑的站 / 找不到来源的值 / 记的快照在来源库找不到.

解析代码改了之后, 第一层快照可以用存着的原文重新解析出新快照 (旧的按取代链保留), 见 [recompute.md](recompute.md)「用存着的原文重新解析」.

## 演员表改动的依据记录 (fork, Q336)

程序 (或人) 改演员名单、改共演记录状态时, 把当时的理由追加进 `lineage.db`; 只描述, 不改名单、不改判定. 表结构、原因码、反证口径见 `lineage/cast_changes.py` 开头的说明.

- **两张表**: `cast_changes` (一部片上一个人的一次变动一行: 加入 / 删出 / 改名 / 改连接 / 共演记录状态), `change_reviews` (线程审核清单导入的结论, 不是用户决定).
- **取代键**: `(metadata_id, person_key, track)`, `track` 分名单 (`cast`) 与共演状态 (`costar`), 互不取代. 当前行 =「现在为什么在 / 不在」. 历史按 `occurred_at` 排, 不按 id (补记插在历史中间).
- **可信度**: `recorded` 写入当时记下 / `reconstructed` 事后按快照推出 / `unknown` 依据未留存 (`searched` 写查过哪里).
- **原因码**: `Reason`; `unexplained` 是有信号但对不上任何一条 (自检计数), `evidence_lost` 只由补记用. 中文一句话在 `reason_text`, 程序生成.
- **接口** (全部只读):
  - `GET /api/lineage/movie/{metadata_id}`: `cast_changes` (按发生时间升序); 演员字段行带 `supporters` (支持她的全部来源键).
  - `GET /api/lineage/actor/{actor_id}/cast-changes`: 这位演员的片 (含改连接走掉的), 降序分页.
  - `GET /api/lineage/cast-changes`: 全库, 按 `reasons` / `certainties` / `changes` / `unexplained_only` / `current_only` / `since` / `until` 筛选, 分页.
  - 共演记录 (`CostarItem`) 带 `evidence` (这个人当前行) 与 `history` (状态变化); 库里 `basis` 为空时接口退回读这里的摘要, 不改主库.
- **界面**: 影片详情「来源与记录」(每个演员「N 个来源」, 「演员表改动记录」)、演员详情「作品表改动」、待处理「共演补充」的「依据」「历史」、`/data?tab=history&view=cast`、离线重算结果里的原因预览 (`GET /api/recompute/results/{metadata_id}` 的 `cast_changes`).

## 缓存与可疑站

快照带 `_identity` 标记 (`excluded` / `held` / `disputed` / `demoted` 的缓存模式都重新请求; 只有 `released` 的复用). 被排除、定不下、存疑的站提供的任何东西 (图片、预告片、评分、外部 ID、链接、剧照) 都不能进库值; 降级的站只在没有别的站有值时才作最后的来源.

## 守卫的盲区与静态扫描

动态守卫只看得到 ORM 的 `before_update` 和经会话执行的 `update(Metadata)`; 连接上直接执行的核心 `insert(...).values(...)`、`...__table__`、`bulk_*_mappings`、手写 SQL 文本、executemany 都绕得过去. 契约测试 `test_functions_that_write_metadata_declare_a_lineage_scope` 用 AST 扫描整个 `src/amane`, 凡是这些写法写 `Metadata` 表的函数, 必须带 `@lineage_entry` (或由调用者全部带范围) 才通过; `test_scanner_recognizes_every_core_write_form` 守着扫描自己认得全这几种写法. 仍不覆盖的: 通过变量间接传给 `update()` 的目标 (`stmt = update(model)`, model 是变量), 这种写法目前源码里没有, 出现时扫描认不出, 需要靠评审.

## 兜底站失败记录与自动补抓 (fork)

兜底站 (第三段) 请求出错 / 被拦 / 超时记进表 `rescue_failures` (每影片×站一行: status / reason / wanted / costar_only / task_id / retries / resolved_at / source); 站点健康在 `rescue_site_health` (连续失败数、`faulty_since`、`last_recovered_at`). 查无此片不记; `cooldown` 记失败但不计站点健康. `wanted == ["*"]` 表示回填行 (原因没记): 影片仍有任一关键字段空才补抓. `costar_only` 行不自动补抓.

- 站点缺口列表 (`lineage/site_gaps.py`) 含 `source="rescue"` 的行, 可一键补抓 (`only_sites` + `fresh_sites` + `no_organize`, 点名的兜底站照常请求).
- 规则登记带 `refetch` (`rule_changes_movie.MOVIE_RULES_REFETCH`) 时, 重算与采用做完后给「因没拿到该站名单而共演待审」的片 (列在 `MOVIE_RULES_REFETCH_DATED` 的登记改为实体发售日取自该站快照的片, 发售日锁定、弃置的不动: `rule_reruns.py::films_dated_by`; 列在 `MOVIE_RULES_REFETCH_TARGETED` 的登记 (fork) 改为 `handlers/rule_targets.py` 给这条登记挑中的片, 如 `dmm-catalog-dvd-cid`: DMM 最近一次没搜到而系列清单里有它 DVD 编号的片) 各排一次补取 (`only_sites` + `ask_named`: 不看第三段触发条件也请求), 只排这一次. 补取没做完时 `FacetRuleRerun.settled` / `underway` 不算走完 (批量刮削后的查重、NFO 过期检查等它); 它不挡演员、分类登记往下排. 重跑分组要排的任务全部复用了别处已排的时返回 `RERUN_ALREADY_QUEUED` (当已排上), 与上一组没做完 (`None`) 分开.
- 演员规则登记带 `reparse` (解析改了的站) 时, 离线重算每位演员之前先用存着的原文重新解析这些站的快照 (`sources/reparse_actor.py`): 有值的项变空、作品变少的保留旧快照, 解析出错的保留旧快照, 都记在第二层 `actor_reparse_checks`; 没存原文的默认不联网, 只记「没存原文, 等缓存到期」, 快照满 `cache_max_age_days` 后走到期刷新时存下原文; 条目开了 `refetch` 的站才排一次只抓该站的刮削 (只用于旧代码解析错了又没有原文的情况, `note` 写明理由与估计请求数).
- 站点连续失败达 `scraping.rescue_fault_threshold` (3) 后首次有答复即视为恢复, 自动为未解决的行排补抓 (`scraping.rescue_auto_retry` 默认开, 每行最多 `rescue_retry_max`=2 次, 每次最多 `rescue_retry_batch`=200 部). 补抓无新 worker 参数, 不涉及 bootstrap / runtime 两处传参.
- 按退避自动重试 (`handlers/rescue_backoff.py`, 启动时挂上定时检查, 每 10 分钟一轮): 补「站点没被判故障」的零星失败, 以及没发出请求的几类 (`cooldown` / `rate_limited` / `archive_budget` / `queue_timeout` / `archive_failed`, 外加 javlibrary 的 `fetch_timeout`; `db/repos/rescue_failures.NO_REQUEST_REASONS` / `NO_REQUEST_SITE_REASONS`, 这些本来就不计入站点健康). 对象: 未解决、非 `costar_only`、`wanted` 现在仍有空字段、站点此刻没判故障的行; 退避 1 / 6 / 24 小时 (距上次补抓, 没补抓过距上次失败), 次数上限沿用 `rescue_retry_max`, 与恢复补抓共用 `retries` (最近一次失败是上面这几类没发请求 / 被限流的行不受上限, 按 24 小时一档继续; `rescue_backoff.capped`); 任务优先级 -2 (低于普通维护任务的 -1), 排队的刮削多于 20 个或队列暂停时这一轮不排, 每轮最多 20 个; 只补抓这一个站 (`only_sites` + `fresh_sites`), 一律 `no_organize`. 开关沿用 `scraping.rescue_auto_retry`.
- 缺项的低优先级补问 (`handlers/online_check.py`, 表 `online_checks`, 同一个定时检查每小时一次): 离线重算会把项算空、新接入的站没问过旧片, 而离线重算不联网. 查必需项; 自动补问开着 (`scraping.online_backfill`, 默认关, 开了会用登录账号) 或有人发起了补问时再加导演、系列、评分、预告片、厂牌、演员、剧照、简介. 每部缺项的片记下答复过的站; 能给这几项的站 (主路由全部; 兜底站只在第三段会因该项为空去问它时算; 片商专属站只收自家前缀) 还有没答复过的, 就排只点名这些站 (`only_sites`)、复用快照、`no_organize` 的刮削, 期间完整度判「没刮到」(还没问), 都答复过仍缺的判「来源没有」. 没答复的按 1 / 3 / 7 天再排, 排满 4 次停下 (仍算没问到; `POST /api/online-backfill/retry` 重新放回). 量: 优先级 -4; 队列里有正常刮削时不排; 在途最多 40 部; 有请求预算的站最多用掉每小时 / 每天上限的一半; 停用、熔断、判故障、6 小时内撞过验证或限速的站不点名、不计次数; 一部片按 2 次请求估, JavLibrary 按 6 次. 发起补问: `POST /api/online-backfill/start` (`daily_share` 可不填) / `stop`, 或「日志与数据」页; 状态存数据目录 `online_backfill_run.json`, 重启后照旧. 每天份额只由发起人填, 程序和设置没有默认值; 填了才对没设每天上限的登录账号站限 (按补问最近 24 小时真正发出的请求数, 记在任务参数 `daily_share`, 发请求前的总闸执行; 用完记 `backfill_share`, 与站点预算的 `budget_exhausted` 分开, 「预算恢复后补抓」不认它), 不改站点设置、不弹提醒; 请求间隔与每小时上限照旧. 缺必需项的、命中率高的站先问. 库里没有文件的片只记不问, 弃置的不记. 进度 `GET /api/online-backfill`. 演员资料缺项同一通道 (`actor_site_backfill.queue_actor_gap_backfill`): 每位演员每站只排一次, DMM 排最后.
- 「答复过」与「查无」记忆 (`sources/answered.py`, 读来源库): 取到快照或明确答复没有算答复过, 请求出错不算. 同一站同一番号上次答复「没有」, 发行 90 天内 (或不详) 3 天、其它 60 天内的刮削直接沿用、不发请求也不记尝试; 用户手动提交的重刮 (`recheck_misses`)、`use_cache` 不含 `metadata`、点名重刮 (`fresh_sites`)、指定详情页与首选内容编号时照常请求. 改了番号规则或某站解析代码, 在 `ANSWERS_INVALID_BEFORE` 登记生效时间, 此前的「没有」作废. 作废对缺项补问的记录 (`online_checks`) 也生效: 记过答复过、别处又没有仍有效答复的站重新问, 次数重新算; 时刻还没到的不生效, 登记时取开发版装好重启的时刻. 剧照、封面兜底回合同样沿用, 连同本次刮削刚答的「没有」. 演员另一套 (`sources/actor_answers.py`, 作废登记 `ACTOR_ANSWERS_INVALID_BEFORE`): 库里没有该站快照、最近一次是「没有」且不满 `cache_max_age_days` 时不请求, 按站补抓排队时就跳过; 名字、编号、详情页网址或生日比上次问的多了 (gfriends 查本机索引, 不沿用「没有」), 手动重刮、点名站、核对模式、不用缓存时照常请求.
- (fork) 「暂时找不到 (无源)」(`handlers/source_gap_classify.py` 判定, `handlers/source_gaps.py` 盘点与再试, 表 `source_gaps`): 按影片×资料项记. 管的项是封面、海报、剧照、预告和当前必需项. 归类: 有站给过值但库里没采用 → 不归找不到; 有地址: 全部 404 / 占位图 / 按规则不采用 → `dead_urls`, 有地址暂时失败 → 暂时失败, 有没下过的 → 还没问完; 没地址且问过的站都没给 → `no_url`; 问全了是 `nosource`, 还有站没问且没有谁会自动去问是 `partial`. 装上后每个代码版本自动盘点一次 (任务 `source_gap_scan`), 之后挂在每小时的定时检查上做增量, 联网刮削写库后只重判这一部; 盘点不联网, 整表删掉重跑结果相同 (再试记账除外). **第一次盘点只记现状, 不触发任何再试** (下面的旧 NFO 简介除外). (fork) **取自旧 NFO 的简介** (`field_sources.plot` 以 `local_nfo` 开头, 网上一给值就该换) 在盘点里仍按缺判 (简介是管的项时): 界面完整度照旧算「有」; 补问不问它, 所以没问过或「没有」已作废 (`ANSWERS_INVALID_BEFORE`) 的站在记录里不算处理过, 下一轮检查就排 (限速与排队规矩同下; 候选站与刮削引擎的请求条件一致, 例如 `wayback_mgstage` 只在 MGS 番号且片长对不上文件 (`runtime_unmatched`) 时才算候选), 还在有效期内答过「没有」的站不重问, 之后按时间再试; 没问全记 `partial`, 这些片也出现在「暂时找不到」的记录与汇总里. 再试起因: 新接了能给这一项的站或资源兜底 (`RESOURCE_FALLBACKS` 登记带版本号) / 某站解析或检索改了 (`ANSWERS_INVALID_BEFORE`) / 别的任务刮到了新值 (只记「找到了」) / 按时间: 没有地址的按「查无」记忆 (新片 3 天, 其余 60 天), 地址不能用的按占位图 (3 / 30 天), 最多 3 次, 前几种与手动不计次. **暂时失败的项** (请求出错 / 被拦 / 撞验证 / 限速 / 没发出请求, 或地址下载暂时失败) 按退避再试 (清单 E-15, 三档与兜底补抓共用 `handlers/retry_steps.BACKOFF`): 这次失败后 1 小时、下次 6 小时、再下次 24 小时, 单独计次 (`source_gaps.failed_retries`), 三档用完与上面一样停止按时间再试 (新来源与手动照样); 重新得到明确答复时归零; 「全部再试」也包含暂时失败的项 (停止与否、归零、是否包含这三条是本 fork 定的); 有未解决兜底失败记录的站仍由兜底补抓排, 这里不重复问. 在每小时的定时检查上排, 实际时刻最多晚一个检查间隔; 撞验证 / 限速的站在 6 小时暂停期内不点名、不计次; 只重下图片而地址还都被各自的下载再试间隔挡着时等放行了再排 (`address_held_until`); 要问的站一个名额都没有、又没有只需重下的项时整部片不排. 排队规矩与缺项补问相同 (优先级 -4, 有正常刮削时让位, 两者在途合计不超过 40 部, 同一套站点预算与停用判断, 开关是 `rescue_auto_retry` 或有人发起了补问), 死链重下每轮最多 20 部. 接口: `GET /api/metadata/{id}/source-gaps` 逐站记录 (现算), `POST …/source-gaps/retry` 立即再试, `POST /api/online-backfill/nosource/retry` (`dry_run` 只估请求数) 与 `…/rescan`; `GET /api/online-backfill` 带 `nosource` 汇总. 出口: 请求记录 (`resource_fetches.detail.exit`、`page_fetches.exit`、`fetch_attempts.exit`) 只存出口名, 旧记录为空, 界面写「当时没记出口」; 浏览器渲染页不记.
- (fork) 预告片备用来源 (`media/trailer_fallback.py`, 随图片下载执行): 各站地址一个也下不到 (含地址还在但已 404) 时依次试 DMM 其它清晰度地址 → 网页存档里这些地址的副本 (清晰度从高到低) → javdb 的地址 (R-29 排最后). 存档副本的资源键是合成地址 `web.archive.org/web/id_/<原址>`, 写进影片预告片地址表, 查无记负缓存. 两个开关在模块顶部: `USE_JAVDB_WHEN_ONLY` (现为不用: 用户要先看水印)、`USE_LOW_RES_ARCHIVE` (用). 详情页按地址标「来自网页存档」/「来自 javdb, 可能有水印」. 聚合里 javdb 的预告地址同样排在最后. javdb 详情页改版后页面里没有视频地址, 只有播放器上的取地址接口 (`data-url`): 只在别的来源都没有可用预告时才另请求 (`handlers/javdb_preview.py`, 刚解析过详情页时一次请求, 否则两次), 结果记在 javdb 快照的 `_preview` (「没有」在查无记忆期限内不再问, 用户要求重取图片时照问); 开关关着时只记地址、不下载、不进预告地址表.
- 点名补抓的按需站走主路由, 第三段报告里没有它: 它答复了也记进兜底结果 (`named_site_answers`), 否则失败行一直未解决、同一页反复抓.
- 固定失败 (`rescue_permanent.py`): 重试也不会变好的失败不再自动重试 — `hmv` 的 `age_verification` (年龄确认拿到空壳页)、存档站 (`wayback_dmm` / `wayback_official` / `wayback_mgstage`) 对之前失败过的片答复「存档页不是该作品 / 没有这部片」(`not_found`). 失败行 `status = permanent` (保持未解决, 原因留在 `reason`), 不计入站点健康, 退避补抓与站点恢复补抓都跳过; 站点缺口清单 (`GET /lineage/site-gaps`) 单列 `state=permanent`, 默认补抓 (`failed` / `circuit_skipped`) 不含它, 手动补抓传 `states=["permanent"]`; 任务详情 `rescue_failures` 分开标固定失败与暂时失败, 暂时失败带下次自动重试时间 (`next_retry_at`; 清单项也有). 之后该站对这部片取到结果就照常解决. 日志 `rescue failure marked permanent`. 存档剧照兜底 (`wayback_stills`) 有旧缺口、这次存档兜底没跑而剧照也没到手 = 本来没有可补的, 记 `not_found` 关闭缺口 (日志 `archive stills gap closed: nothing to fill`). 翻译服务返回 404 (模型不存在) 是翻译的固定失败 `model_not_found`: 不重试, 翻译器冷却 10 分钟不再发请求 (日志 `LLM model not found, not retrying`), 任务结果标「固定失败 (模型不存在)」.
- 自动结案 (`handlers/rescue_failures.py::resolve_filled_elsewhere`, 设置 `scraping.rescue_resolve_filled`): 想补的字段现在都已有值的未解决行标 `resolved_by='filled_elsewhere'` (`costar_only` 行与 `wanted` 为空的行不动). 启动顺序在 `app/bootstrap.py`: 迁移 → 恢复未完成任务 → `align_queued_priorities` → `resolve_filled_elsewhere` (全库一次) → `cancel_unneeded_followups` → worker 启动; 之后每次刮削写库后 `record_rescue_report` 对这部片再跑一遍. 撤销: `POST /api/maintenance/rescue-filled/revert` (按 `resolved_by` 恢复成未解决).
- 存量回填是迁移 `7c3e91d2a5b8_rescue_failures_backfill` 里的数据步骤 (升级时从历史刮削任务结果里补失败行; 降级删除 `source='backfill'` 的行, 可还原). 口径与实时一致: 没有失败原因的 failed / timeout 当「查无此片」(不记失败), `cooldown` / `queue_timeout` 不计站点健康, `skipped` + `nothing_to_fill` 算已解决; 只写未解决且影片仍在库的行.
- 任务列表的「兜底站失败」徽标 (任务列表项 `rescue_failed`: 该任务记的兜底失败行里还有未解决的) 与任务结果面板的失败提示已做; 按它筛选的列表过滤暂未做. `outcomes_from_report` 把「没有失败原因的 failed / timeout」(站点 200 但无数据) 当 `not_found`, 不记失败; 站点补缺口列表只列「当时想补的字段现在仍为空」的失败行.

## 图片与头像的取用规则 (fork)

下载到的文件要先过完好性判定 (`media/content_check.py`): 网页、播放列表当图片或视频收到的, 以及认得出是图片却不能整张解码的 (下载被截断), 一律不登记, 按原有的失败重试走.

剧照 (`media/stills_round.py::acquire_still_set`): 逐站下载, 某站一张不缺 (缺的都是已下架或不可用) 就停; 不齐接着试下一站, 全部试完取下到张数最多的一站; javdb 排最后.

封面本身是竖版正面图时不从它上面裁海报: 来源海报够高就用来源海报, 否则封面够高就直接当海报.

取值时丢掉 (`aggregate/media_urls.py`): 只有图床根地址的网址; DMM 样式预告片网址里的商品编号与本片任何已知编号都对不上的.

(fork) **预告片取最高码率** (`utils/trailer_quality.py`, 用户 12-08): 候选跨站按文件名看得出的清晰度从高到低排 (DMM `sm` < `dm` < `dmb` < `mhb` < `hhb` < `hhbs` < `4k` < `4ks`, 或 `1080p` 这类写法), 看不出的排在后面并保持字段链顺序; 下载按序尝试, 命中即停. 站内同样从高到低: FANZA TV 接口不说有哪几档, 列出 `{cid}_{mhb,dmb,dm,sm}_w.mp4` 全部; D2Pass 1080p 在 720p 前; r18 镜像一部片有多行时取最高. 不登记规则变更: 已有的预告片只在以后重刮或用户点重取时按新规则取, 不做全库重下.

头像 (`aggregate/actor_avatar.py`): 占位图与横图 (宽超过高 1.2 倍) 不用, 短边不到 120 的排最后; `/avatars/` 下的头像不做水印判定.
gfriends 只凭名字找图: 名字是通用名 (只有名没有姓、罗马字、库里另有别人叫这个名字) 时而资料页列得出作品时, 要有写了这个名字且作品对得上的一页; 同一张图另一位演员是凭全名查到的, 通用名一方不用.

### 存量一次性体检与补齐

`media/image_upkeep.py` 在启动约一分钟后于后台分批执行一次 (进度记在数据目录 `image_upkeep.json`):

1. 已登记资源逐批体检 (只读文件尾部, 缺结束标记的才整张解码), 坏文件打标记并按原网址重取; 头像上误打的水印标记去掉.
2. 从没下成功的 javdb 头像重取.
3. 剧照没有一组下齐、预告片从没下到或网址挂错、官网封面没下过或合格却没用、海报从竖版封面裁出的影片, 各排一次「只重做图片」的刮削. 不设部数上限, 查到的一次排完; 有正常优先级的刮削在排队或运行时等它跑完再排.

版本号 (`UPKEEP_VERSION`) 提高时重做一遍.


下到了但不采用的网址 (占位图、水印图、网页当图片) 记在数据目录 `image_rejections.json` (`media/rejections.py`), 下次直接沿用结论,
不下载. 重新下一次: `RULE_VERSION` 变了、拒收满 30 天又有调用方来要、不用缓存重新取图、或把这份内容判成正常图. 下载失败与只按大小怀疑的不记. 下载失败的图片网址按 `resource_fetches` 里的历史决定隔多久再取 (`media/fetch_backoff.py`, 不另存状态; 预告片只有 404 / 410 按此隔开, 连不上照旧; 存档副本另用自己的负缓存), 跳过时给调用方的结论与真的失败相同; 不用缓存重新取图、用户手动重取图片 (`ScrapePayload.refetch_images`) 或 `recheck_hours=0` 不拦; 要重试的网址都还在间隔内时, 自动补图照常计次但排到最早到期之后; 最早也要 2 小时以上的不再自动排.
剧照怎么从各来源组里挑见 `media/still_choice.py` 开头的说明 (刮削与整理同一套; (fork) 版次与文件不同的组由聚合在 `raw` 上打 `_stills_other_edition` 标记, 挑整套时画面不同的排到最后: 本机缓存里两边都有图时拿该组前 `stills_compare_count` 张与同版次组比感知哈希 (距离不超过 `stills_same_picture_distance` 算同一画面), 同一批画面不让位 (同版次某组张数不少 (按本机已有的算)、长边不小, 且张数更多或长边大到 1.2 倍时例外, 换过去没有损失); 比不了时只有重制版 (标记值 `redrawn`) 让位); 存量补下不向 javdb 发请求. (fork) 库里现用那组与挑出的是同一批画面时留用现用, 挑出的张数更多或长边大到 1.2 倍才换; 官方组之间张数大小一样时文件版次的组在前; 现用组按地址重合认, 挑出的组重合不少于别的组时不换.
