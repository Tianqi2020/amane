# LLM 能力

> 入口: `src/amane/llm/`. 本文记录 LLM 接入层、dspy 边界, 以及翻译在刮削管线中的位置.
> 配置分层见 [config.md](config.md), 刮削管线见 [task-system.md](task-system.md).

## 端口抽象

翻译经 pydantic-ai 接入上游: `llm/model.py::build_model` 按 `ApiType` (chat / response / anthropic) 构造 `Model`, 与助理、旧 NFO 冲突裁决 (`llm/adjudicator.py`, 配置 `nfo_import`) 共用同一套 provider 映射, 但三者的凭据与配置各自独立 (见 [agent.md](agent.md)). 裁决器的 `try_adjudicate*` 把请求失败返回为 None, 供手动重试区分「失败」与「没把握」; 刮削路径的 `adjudicate*` 仍把失败当作无法判断.

**冲突审核尽量不转人工 (台账 Q68)**: `nfo_import.order_fields` 里的字段 (不含演员与发行日期) 与发行日期不进下列流程, 由 `reconcile` 按来源顺序或日期规则直接定值 (`Verdict.RULED`). 审核页「重试」对这些字段同样不问模型: 按该片类型当前的 `content_routes` 与 `OrderRule` 定值, 写库后解开该字段的锁 (`review_retry.py`; 程序按判定改值不加锁, 写入前已有的锁保持, 见 data-model.md「字段锁定」). **旧 NFO 导入不加锁** (旧 NFO 是排在最后的第一层来源, 裁决是第二层记录, 每次按当前规则重算, 只有用户加的锁才锁, 契约见 data-model.md「字段锁定」). 带旧 NFO 的重刮与「重新开始」重导在写库前解开范围内 (`RECONCILE_FIELDS`) 没有用户证据的锁 (`handlers/untouched_context.py::plan_lock_release`, 随 `upsert_metadata(release_locks=...)` 同一事务再核对); 有证据的锁与该字段的判定行原样保留 (待审行理由写 `LOCKED_FIELD_NOTE`, 不被「重新裁决」选中). 没读旧 NFO 文件的刮削不解锁, 改用库里的 `local_nfo` 快照比对, 已有判定且两边的值没变的沿用 (`memo_from_reviews`). 审核页重试对用户锁着与值被手改的字段一律跳过并写该理由, 全部由规则定值的重试不需要大模型. 其余字段的处理顺序如下, 刮削与审核页「重试」走同一套 (`handlers/conflict_rules.py`、`llm/adjudicator.py`):

- **旧 NFO 独有的演员 (比对前先筛, 台账 Q178)**: `conflict_rules.screen_legacy_actors` 在 `ScrapeHandler._judge_against_nfo` 与审核页重试 (`review_retry._retry_fields`) 里先于 `reconcile`: 旧 NFO 的人必须是网上合并名单里的某人 (认人用聚合同一口径 `actor_merge.costar_matcher`: 演员库实体合并展示名与别名的 id、括号旧名、繁简) 才进比对, 站点单独给过但合并没采用的也算独有. 有名单时按 `LEGACY_ONLY_ACTOR_POLICY` 处理, **按这部片有没有官方名单选策略**: 有官方名单 (`actor_merge.OFFICIAL_ACTOR_SITES`: dmm / r18dev 一组、存档旧页、片商官网里会核对品番的站 (official、mgstage、prestige、deeps、gloryquest、nagae、waap、mousouzoku、aurora); giga、faleno、dahlia 不核对页面品番, 不算) 时用 `LEGACY_ONLY_ACTOR_POLICY_OFFICIAL` = `DROP` (用户 2026-12-15 定: 官方名单没有的人, 只有旧 NFO 与某一个非官方站 (javbus 等) 列着不够; 旧 NFO 多半是 MDCx 从 javbus / javdb 抄来的, 不算独立来源; 要留得有另一个独立站点组 (不含官方组、不含旧 NFO) 也写过, 即下面的原始写法保护; 用户在共演待审里采纳过的人照旧保留; REAL-923 的 那々未 就是这样被去掉的); 没有官方名单、只有聚合站给了名单时用 `LEGACY_ONLY_ACTOR_POLICY` = `DROP` (用户 2026-12-16 第六批改的, 原为 `PENDING`: 名单不动、转待审; 旧 NFO 单独不算证据, 待审里这类行 184 条, 多半是网上名单里某人的旧艺名 / 异写; 只有一个站点组写过的由共演补充核实, 说明里写「有站点组写过的由共演补充核实」; `PENDING` 路径仍保留, 改常量即可恢复). 去掉之后剩下的旧 NFO 演员都已在网上名单里 (`LegacyActorScreen.covered`) 时直接采用网上名单 (规则裁决, 不问模型; 刮削与审核页重试 / 离线重审同一套). `DROP` 去掉时 (判定行 `nfo_value` 存完整名单, `evidence[DROPPED_ACTORS_KEY]` 记去掉了谁, `legacy_nfo.effective_nfo_value` 还原比对值, 筛选说明不写进理由字段, 否则空理由的待审行会被当成模型答过); 所有站都没名单则保留并在 `field_notes["actors"]` 标低把握; 与网上名单一个人都对不上的不筛 (交给身份核对). 原始写法保护: 旧 NFO 名字 (比对键归一, 含括号旧名) 被至少 `WRITTEN_PROTECT_MIN_GROUPS` (默认 2: 旧 NFO 多半从 javbus、javdb 刮来, 只有一个站点组写过加上旧 NFO 算不上两个独立来源) 个站点组的原始名单写过就不筛, 不看合并名单里是否已换成演员库规范名; 同一份旧 NFO 名单里把同一人写两遍 (演员库里互为别名) 时, 匹配器不会把同一份名单里的两个写法连成一人, 靠这条保护兜住. 判定行 `evidence[WRITTEN_BY_KEY]` 逐个写明进筛选的名字是「只有一个站点组写过（站名）」还是「没有任何站写过」. 已知限制: 旧 NFO 名单整份全错、身份核对又判成同一部时, 筛选不起作用. 用户锁着的演员字段不筛. **补挂 (台账 Q185 后续)**: 之后这个名字成了别名、建了展示名实体、或做了演员合并 (别名并入) 时, 名单里有它却没挂上的影片要回头补挂: 写事务里记下「刚能解析的名字」(`actor_lookup.RELINK_NAMES_KEY`: 新建演员的 `after_insert`、`add_actor_aliases`、`swap_actor_display_name`), 提交前钩子 (`Repository._enqueue_created_actors`) 只把名字转记进会话 (`RELINK_AFTER_COMMIT_KEY`), 提交并释放写锁后 `Repository._relink_after_commit` 先在只读会话里找出名单含这些名字的影片 (`facet_helpers.film_ids_with_actor_names`, 全表扫描不占写锁), 再开短写事务对候选影片调 `relink_unlinked_actor_films` (演员名单被锁定的不动), 再跑一遍 `clean_actor_names(align_keys=True, legacy_unlink=True)` 与演员关联行重建 (名单里的别名写法换成展示名, 变化经 `note_changes` 记溯源), 不联网、不重刮. 存量: `ACTOR_DUP_MERGE` 非预演跑完后调 `Repository.relink_unlinked_actor_films` (名单人数多于关联行数的影片逐部核对补挂); 日志 `relinked_films`. 注意: 名单里换成展示名后, NFO 里的旧写法要等下一次 NFO 同步 (`facet_dedup.sync_nfo` 或 `NFO_FIELD_SYNC`) 才变. **旧 NFO 独有的人不建演员实体 (台账 Q185)****旧 NFO 独有的人不建演员实体 (台账 Q185)**: 至少有一个网上来源给了名单、而某人只在 `raw["local_nfo"]` 的名单里 (`actor_merge.legacy_only_names`; 过期、身份未放行的快照不算网上来源) 时, 自动刮削写入 (`clean_actor_names(legacy_unlink=True)`) 与重建关联行的路径 (`facet_helpers._link_ids_by_film`) 都不为他新建 `Actor`: 名字照原写法留在 `Metadata.actors` (NFO 照写, 不丢信息), 只是没有关联行; 库里已有同名展示名实体 / 用户采纳过的名字照常挂上; 之后有网上来源写了他, 下次写入就建出来. 所有来源都没有名单 (旧 NFO 是唯一依据) 时不适用, 照常建. 只对自动刮削写入生效: 手动写入的名单 (手动加的名字)、字段审核 (Q178) 里用户选了「保留 NFO」写入的名单照常建实体, 演员名单被用户锁定的影片重建关联行时也不再算旧 NFO 独有; 没建实体的名字保持原来在名单里的位置.
- **规则 1 (先于大模型)**: 两边写法不同的演员, 在库里演员别名表里是同一人 (`Repository.actor_ids_by_name`: 展示名或唯一别名命中, 同名歧义不返回; 没有别名时按名字比对键), 归一后两边名单相同 -> 保留 NFO. 只按名字本身比对、不拆括号: 网上写成「新名（旧名）」、只靠括号里的旧名才对上的, 不在模型之前定, 交给模型.
- **带打码的旧 NFO 简介 (先于大模型)**: 旧 NFO 的简介里有盖住字的打码 (`unmask.has_word_mask`; 只有 × * 分隔符的不算), 多半是照打码的日文译的. 网上日文简介还原后没有定不下的打码 (`unmask.unresolved_masks` 为 0, 含本来就没打码) -> 选 ONLINE, 随后照常还原、按还原后的原文重译; 还有定不下的 -> 留待人工、期间沿用 NFO (状态待审、不记把握度、理由写定不下几处). 都不问大模型 (`conflict_rules.masked_plot_rule`). 网上没有简介 (只有 NFO, 不冲突)、网上简介已是中文、关闭 `unmask.enabled` 时不套这条. 简介在 `nfo_import.order_fields` 里 (默认在) 时按来源顺序定值、不到这一步: 默认来源顺序里旧 NFO 排最后, 网上简介胜出, 之后同样还原、重译; 这条规则只在简介交给大模型裁决时起作用.
- **请求**: 一部片的冲突字段 (含简介) 默认合成一次请求 (身份问题照旧带在同一次). 答复为空 / 无法解析 / 含拒答 (选「无法判断」而理由开头是拒绝; 开头可带「抱歉，」; 「I cannot determine / unable to tell / 我无法判断 / 评估 / 确定」这类是正常的无法判断, 不算拒答) 时, 才拆成「简介」与「其余」两组重问; 一组失败不连累另一组. 失败组 (请求失败或答复无法解析) 的裁决带 `Ruling.failed`: 刮削路径当作无法判断, 审核页重试不动记录、计入失败; 拆开后每组都失败才整体返回 None. 失败的裁决与身份结论 (`IdentityRuling.failed`) 的理由以 `enums.FAILURE_REASON_PREFIX` 开头并写失败类别 (`ClaudeCliClient` 的 `CliAnswer.failure`: 内容审核拦截 / 超时 / CLI 退出码 N 等, 不带原始报错): 身份审核记 `UNAVAILABLE`, 字段审核记待审; 两者仍属 `list_unadjudicated_files` 的「没经过大模型」, `ruling_from_review` 不沿用. 没有备用模型设置, 被拦截时不换模型重试.
- **简介拒答规则**: 简介组空正文、正文开头明确拒绝、或判「无法判断」而理由是拒答时, 保留 NFO 简介 (旧 NFO 的简介是用户整理过的), 理由记 `PLOT_REFUSAL_REASON`. 简介组答复非 JSON 但不是拒答 / 请求失败不套这条.
- **演员兜底规则 (后于大模型)**: 只在大模型判「无法判断」或把握低于门槛时才用, 绝不改写大模型已定下的裁决; 需两边演员有交集, 且 NFO 里的演员按演员库 / 来源性别不是全为男; 规则 2: 网上演员名单恰好只有一个站点 (同站多语言算一站) 给出 -> 保留 NFO; 规则 3: 与 NFO 名单一致的站点数不少于不一致的站点数 (且至少一个) -> 保留 NFO. 同一人、只靠括号里的旧名对上时先按括号方向定: 网上有人写「新名（旧名）」而 NFO 对应的人没带括号 -> 选 ONLINE (理由「同一人, 网上名单带新艺名」); 反过来 NFO 带括号、网上只有旧名或新名 -> 保留 NFO (理由「同一人, NFO 名单带新艺名」); 两边各有人带括号的不按这条定, 接着看规则 2、3. 多个站点互相矛盾且没有一个与 NFO 一致的留给人工. 规则裁决 (`Ruling.rule`) 状态记「自动裁决」、不记把握度、加锁, 理由以 `AUTO_RULE_PREFIX` ("兜底规则:") 开头, 不用 `RULE_REASON_PREFIX`. 没有大模型 (未启用) 时不套规则; 请求失败 / 答复无法解析 (`Ruling.failed`) 的演员也不套, 落成待审 (理由空或写失败类别), 留给「重新裁决」捡回. 拿不到身份结论而冲突里有简介时, 去掉简介重问一次 (身份 + 其余字段), 简介另按组处理.
- **多数站的值选项**: 片商 / 发行商 / 系列冲突时, 若各站快照里至少 2 个站点 (同站多语言只算一票, 且严格多于第二名) 给出同一个写法, 而它既不是 NFO 值也不是聚合的网上值, 提示词多一行 `majority`, 模型可选 `"majority"`. 落库记为 `NfoReviewChoice.CUSTOM` (值由证据重算: `FieldComparison.majority`), 来源记给出它的第一个站点, 理由末尾附「多数站的值: X」. 重新开始重提刮削时 (`import_untouched`: 手动写入的字段 `field_sources` 记 `manual`, 一律算动过; 旧数据没有标记, 按导入口径比值: 来源仍是 `local_nfo` 且值等于 `nfo_value` 的不论选了什么都算没动过 (判定改选后写不进锁住的字段); 标签比收敛后的集合 (映射、清洗、只查译名表, 不问翻译器), 标题与简介认打码还原记录, 其余按归一后的内容比; 标题与简介的当前值是翻译缓存里的译文 (`TranslationOutputs.is_cached_output`) 且来源是站点或旧 NFO 时算没动过, 没有翻译缓存可用时仍算动过), 状态为自动裁决的 CUSTOM 行在值仍等于重算的多数站值、来源仍是给出它的站点时可以解锁; 人工另填的不动.
- **身份判「不是这部」**: 把握不低于门槛、且各站快照里至少 2 个站点与 NFO 吻合 (标题 / 演员 / 时长三项吻合至少两项: 标题互相包含 (较长一边多出的前后段若不超过 8 字且含数字或卷次词, 当作续作 / 另一卷不吻合, 如「…よ」与「…よ２」「… 第二章」「… 下巻」; 数字含全角, 汉数字只算「第X」「X章/話/巻…」与段末的; 只多出番号或较长的截断 / 补全部分仍算吻合)、`●○` 当通配或相似度 >= 0.8 (两边数字逐个相同、卷次词 前編 / 後編 / 上 / 下 相同); 演员按别名表同一人、比对键相同, 括号里的旧名也算; 时长差 <= 12 分钟; 有视频文件时长时还要求一致站点与文件吻合、被丢站点与文件不吻合, 文件站在被丢站点一边则不改用) 而另有站点不吻合时, 刮削改只用吻合的站点重新聚合 (快照优先取自缓存, 缓存里没有的站点仍可能联网), 再比对一次; 被丢站记入 `excluded_sources`、清掉本片里它们的快照 (下次刮削可重新联网取回); 只重做一次. 重做后在字段审核理由与仍存的身份待审理由里写明「已改用 X、Y 的数据, 丢弃 Z」, 身份待审另标 `DifferenceReason.NARROWED` (模型没给理由时理由只有这一行, 丢弃的站点仍可见; 身份待审没有别的字段可放, 不加迁移). 审核页重试遇到这种情况且还没标 `NARROWED` 时不动结论、记上 `NARROWED` 与「已提交按与 NFO 一致的站点重刮」, 再提交带旧 NFO 的重刮; 已标过的不再重刮, 留待人工并写明原因: 理由里有「已改用…」那一行 (真的重新聚合过) 写「已按与 NFO 一致的站点重新聚合过, 仍无法确认」并保留那一行, 没有 (重刮失败或没重做) 写「已提交过…重刮, 但没见重新聚合完成」. 只有一个站点吻合时仍照旧待审.

- **单轮调用不使用 Agent**: 请求经 `pydantic_ai.direct.model_request` 发出并取 `ModelResponse.text` — 该属性只拼接文本部分, 推理模型写在 `ThinkingPart` 的思维链天然排除; 写进正文的 `<think>` 块由翻译器剥离.
- **传输客户端归属**: 翻译路径自建 `httpx.AsyncClient` (超时 60 秒, 代理取 `network.proxy`) 交给 provider; 助理不传, 由 pydantic-ai 构造默认客户端.
- **重试由 SDK 按其默认策略承担**: Amane 不配置重试次数与退避. SDK 重试结束后仍失败, 或正文为空时, 翻译器返回 `None` 且不抛出 — 调用方保留原值.
- **兼容端点的响应**由 `llm/tolerant.py` 补齐. 翻译与助理共用该适配.
- **`Translator` 协议**是管线唯一依赖的翻译面, `ScrapeHandler` 仅依赖此协议, 测试可用结构兼容的替代实现.

### dspy 边界

翻译不使用 dspy: 它依赖 `dspy.configure` **全局状态**, 与 DI / `AppRuntime._rebuild` 冲突, 并引入 litellm / pandas / numpy 使 Docker 部署偏重; 其价值在 prompt 优化、签名化结构抽取与带 metric 的编译式评估, 翻译用不到. 需要上述能力时再作为独立调用路径接入.

## 翻译嵌入点

接入位置在 `ScrapeHandler.handle`: `aggregate()` 之后、`upsert_metadata()` 之前. 翻译是对 `AggregatedMetadata` 文本字段的**就地变换**, 与 image materialize 并列为聚合后的后处理步骤.

- **按条件跳过**: translator 为 `None` (未配置) 或单字段翻译抛异常时保留原值、不阻断刮削 — 与资源物化同款策略.
- **缓存语义不变**: `Metadata.raw` 仍存**源语言**站点快照; 译文是派生值, 写入 `Metadata` 标量字段.
- **独立限速**: LLM 端点用自己的 `AsyncLimiter`, 与站点 host 限速器隔离.
- **覆盖字段**: 由 `llm.translate_fields` 控制, 取值只有标题、简介、标签; `llm.field_prompts` 的键同样只限这三项 (PATCH 拒绝其它值, 加载磁盘配置时剔除); 新增字段须在 `_translate_metadata` 显式列出 (项目禁反射). 系列不翻译, 文件夹名与 NFO 合集用原文.
- **取自旧 NFO 的标题不翻译**: 落库值须与 `nfo_field_reviews` 记的 NFO 值一致. 译文含 U+FFFD (截断字节) 或开头是明确拒答 (与裁决共用 `llm/adjudicator.py::is_refusal`) 视为没拿到译文, 记 `invalid_output`, 不写缓存, 旧缓存里的同类译文按未命中重译.
- **标签走译名表**, 不逐字段直译 (见下节).

## 人名保护 (台账 Q139)

模型会把假名人名改成编造的汉字 (水谷あおい→水谷蔚), 或把日文汉字改成简体 (斎藤→斋藤). 演员简介与影片简介翻译因此先建术语表, 再做占位符保护与译后校验 (`llm/term_guard.py` 机制, `handlers/translate_terms.py` 口径):

- **术语表只含人名**: 演员简介 = 本人展示名 (必需) + 简介里出现的库内其他演员名; 本人别名、其他演员别名、2 个汉字的其他演员名可省略 (译文丢了不算改名, 保留则必须原样). 影片简介 = 该片演员与导演 (必需) + 这些演员在库里的别名 (可省略); 「本名（别名）」的括号写法拆开. 全库匹配的名字至少 3 字或恰为 2 个汉字, 3 字以内的纯片假名名字不参与.
- **占位符**: 原文里的人名换成 `⟦T1⟧` 送翻译, 译后还原成原文写法 (字间带一个空格的「水谷 あおい」按原样还原); 简繁转换在还原之前做, 还原的名字不经转换. 系统提示词追加占位符说明. 匹配带词边界: 片假名名字前后不能紧挨片假名或「ー」, 字母数字名字前后不能紧挨字母数字 (ニック 不命中 テクニック); 3 字以内的纯平假名名字前面不能紧挨平假名 (うっか|りさん、嫌が|りな、揉ませ|るか、とり|えな 不算名字), 但前一个字是「の と た る に く」时仍认作名字 (「…の|ひまり」); 重叠时长名优先; 原文本身带 `⟦` `⟧` 时不替换, 只做译后核对.
- **容错**: 模型把占位符写成 `[T1]`、`【T1】`、`⟦Ｔ１⟧` 也认, 但只认本次范围内的编号; 占位符丢了但译文里直接写出了原样的必需名, 也算通过.
- **译后校验与重试**: 必需名字没有原样出现在译文里 → 跳过缓存重试一次 → 仍不合格记失败 `names_altered`, 不入库. 演员简介记 `failed` (`error_kind=names_altered`); 影片简介保留原文并计入翻译失败字段; 库里已有目标语言的旧简介时留着旧简介、不用外语原文覆盖 (简介要全是中文), 但**仍把简介记进翻译失败字段并写一条警告日志**, 不静默保留. 判断旧简介「是不是目标语言」之前, 先把这部片的人名 (必需项与别名) 从旧简介里去掉 (否则「木下ひまり饰演…」这种好译文会被误判成需要翻译), 同一句循环重复的坏译文 (`utils/text.py::looks_repetitive`: 同一句出现 3 次以上, 或 400 字节以上且压缩率低于 0.15) 不算可保留. 演员简介**强制重译**被校验挡下时, 保留原有的 `ok` 译文, 只在原记录上把 `attempts` 加一并写 `error_kind=names_altered` (状态仍是 `ok`, **`translated_at` 不变**, 仍是现有译文的生成时间); 前端在 `ok` 且带 `error_kind` 时显示「最近一次重新翻译未通过, 仍显示旧译文」; 旧的坏译文要强制重译成功才会更新.
- **片商 / 系列 / 厂牌名不做占位符、不算必需项**: 简介要全是中文, 不能留着片假名片商名. 简介里出现的这类名字只作为参考表写进系统提示词 (`glossary` 参数, 要求写成官方拉丁字母写法或通行写法, 不许音译成汉字, 如マドンナ→玛当劳; 排序去重后进提示词, `overview_prompt_digest(target, glossary)` 含它; 缓存命中不看提示词). 译后轻量检查 (`term_guard.unromanized_glossary`): 参考表里的纯片假名名字没有原样出现、译文又没有任何拉丁字母单词时只记警告日志, 不判失败 (分不清「音译」与「省略」).
- **残留假名: 译不好就保留** (`llm/term_keep.py` 口径, `ScrapeHandler._translate_plot` 执行): 简介译文去掉人名后仍有 4 个以上连续假名时跳过缓存重译一次. 重译把词译成中文就采用重译 (只有重译漏译的假名总数更多时回退, 按长度不按段数, 不因译法不同回退; 回退时把首译写回翻译缓存, 盖掉重译回写的那份). 重译请求失败或重译改坏了人名时用首译, 此时没有合格的第二份译文, 不记保留. 两次译文都原样留着、且是专有名词才记为保留: 原文里恰好被「」或『』括起来, 并且作为完整的词 (前后不紧挨片假名) 在原文里出现至少 2 次, 含片假名, 至少 5 字, 不是叠词、不带谓语词尾、不与类别表重合、不含常见片假名词根 (`data/katakana_roots.json`, 含任一词根即当常见外来语或其复合词). 判据以原文的正面证据 (括起来且反复出现) 为主, 词根表只是辅助: 常用外来语列不全, 只靠词表排除挡不住表外的词; 宁可少标保留 (照报漏译、交人审), 不把常见词标成保留. 其余 (整句、助词与活用碎片、常用外来语) 是漏译, 只记警告日志. 保留只写进这部片简介的字段取值留痕 (记在落库值上, 套话清理之后仍在简介里的词才记) `field_notes["plot"]` (`kept_original:<词>`、`kept_model:<模型>`, 进第二层 `field_values.steps`; 片与任务由记录自带), 简介被锁时不写; 没有全局词表, 也不用占位符保护.
- **性能**: 匹配先用去空格的子串预筛, 命中的才跑带边界的正则, 编译后的正则按名字缓存 (`term_guard.compiled_term`); 对 7000 个名字建一个演员的术语表约 5 毫秒.
- **审核页「翻译此取值」**: 草稿里没有演员与片商, 按番号取库里这部片的再建术语表.

## 标签类别表

标签先收敛到 JavLibrary 类别表 (`src/amane/data/javlibrary_genres.json`, `kind=attr` 的属性类不算分类), 再走译名表; 唯一的管线是 `handlers/genre_canon.py::GenreCanonService`, 刮削与审核改判 / 重试经 `ScrapeHandler._canonicalize_tags` 调用 (总会运行; 翻译只在 `llm.translate_fields` 含标签且有翻译器时), 补救任务 `GENRE_CANONICALIZE` 按批调用同一组方法.

- **顺序**: 生成型丢弃 (`parsing/generated_tags.py`, 拼坏的 `X·4P` 拆成 `X` 与 `3P・4P`) → `GenreCanonicalizer` 判定 → 需要翻译的 (未映射、待判、规范名含假名) 收齐后经 `TagTranslator.translate_names` 一次批量翻译 → 译文回过一次判定 (译文已被映射 / 判成属性 / 表外分类的照办) → 最终名字过治理规则 (`resolve_name`, 被屏蔽的不写、别名改走) → 仍未判定的译文记成待审行 → 去重保序. VR 固定写法原样保留. 刮削与补救任务无论有没有翻译器都走前几步, 只有翻译要翻译器且开了标签翻译.
- **映射优先级**: 库里的手动 / 大模型 / 规则判定行 > 内置种子 (`genre_seed.json`) > 库里来源为种子的行与刚记下的待判占位 (可能是旧版本) > 比对键等于某类别名 (日文名、英文名、两种中文显示名、当前显示名; **不含 JavLibrary 机翻名**, 机翻名只在没有改写时等于显示名; 作品页的 JavLibrary 名字经「学到的类别」与作品页别名认出, 见下条). 比对键先折日文新字体. 自动写入不覆盖手动行. 种子与类别表里显示名撞车的写法按日文名核对 (回归测试保证四种目标语言下每个内容类别的显示名判回自己).
- **学到的 JavLibrary 隐藏类别 (Q102)**: JL 作品页会用类别页 (`genres.php`) 不列的隐藏类别. 爬虫把作品页类别链接 `vl_genre.php?g=<代码>` 的 (代码, 名字) 写进 `MediaMetadata.genre_codes` (只进 raw, 名字是当前语言页上的, 默认简中, 其余语言不另取). `GenreCanonService.learn` 在判定前处理: 名字已判成映射 / 属性 / 保留 / VR 写法的不动 (人工、大模型、种子优先); 其余, 代码在内置表里则名字只当该代码的别名, 不在表里就登记进 `learned_genres` (代码、名字、`kind`、`source=javlibrary`、首次番号; 默认内容类, 只有写法 NFKC 后与内置属性类名字 / 属性别名相同才记属性类) 并并入类别表视图 (`GenreCanonicalizer.add_learned`: 简中显示名用作品页名字, 繁中按字形转换, 日 / 英没有名字, 目标语言是日 / 英时回退原标签交翻译, 翻译失败留原标签). 两种都写一条 `genre_mappings` 行 (来源规则、map、理由「JavLibrary 作品页代码」), 覆盖同名的待审行 (规则占位或大模型待审), 所以刮削与 `GENRE_CANONICALIZE` 结果一致; 写库失败只记 warning, 本次仍按类别判. VR 写法 (`is_protected_vr_spelling`) 永远原样保留, 不会被学成类别丢掉. 刮削取 `result.raw["javlibrary"]["genre_codes"]`, `GENRE_CANONICALIZE` 取库里 `raw.javlibrary.genre_codes` (老数据没有这个字段就只用名字). 学到的类别可作人工映射目标、可改显示名 (`/genres/{code}/name`). 目前只有只读接口 `GET /genres/learned`, 类别表面板还没有列表, 并入内置表是人工改 `javlibrary_genres.json`.
- **判定命中来源计数 (Q104)**: `Decision.source` (`HitSource`: table / seed / manual / llm / learned) 由 `GenreCanonService.hit_counts` 按清洗后去重的标签名汇总 (另有 `plain`: VR 等原样保留的写法; 各项之和 = 总数, `hit_llm` 是判定前已有的大模型行, `new_llm` 是本次新判的); `GENRE_CANONICALIZE` 结果带 `hit_*`、`new_llm`、`pending` 与 `miss_rate = (new_llm + pending) / 标签名总数`, 刮削路径在 info 日志 `genre canonicalize hits` 打同样的计数.
- **复合类别名** (`寝取り、寝取られ` 等) 只拆日文名与两种中文显示名; 拆出的部分命中只当建议: 判成待审并带建议类别, 不自动映射.
- **表外分类 (`keep`)** 的规范名按目标语言写: 简中取规范名, 繁中转字形, 日文 / 英文取组内同语言的写法, 没有就保留原名. 手动判 keep 可用 `keep_as` 并入已有的保留组.
- **显示名优先级**: 译名表手动行 (按类别日文名) > 界面改的显示名 (`genre_name_overrides`) > 内置改写 > JavLibrary 原名. 改显示名前用新值试判 (必须判回本类别, 不与别的类别重名、不撞库里不属于本类别的标签, 否则 409; 新名不许含分隔符), 通过后库里只重算属于本类别的影片, 只改库.
- **待判 (`review`)**: 不挡流程, 判定前按原名保留为独立分类并列在待审页. 待审行记的是翻译后的名字, 原文挂在 `raw_names`; 列表里同一个标签只出一行, 人工判定写手动行 (连同原文), 对影片生效靠 `GENRE_CANONICALIZE` 的 `tags` 载荷 (同时按原文找影片). 大模型判定沿用 `nfo_import.provider` (`llm/genre_judge.py`): 待判标签以 JSON 数组传入并声明是数据, 过长的名字不送; 判定器每次任务现建、用完关闭; 测试里一律用假判定器.
- **不写 NFO**: 收敛只改库; 新 NFO 由整理时按库内数据写出.

## 标签译名表

`handlers/tag_translation.py::TagTranslator` 在 `_translate_metadata` 里处理 `Metadata.tags` (此时已套过取值期治理规则), 译名存 `tag_translations` (`db/repos/tag_translations.py`), 键为 `(match_key(原文), 目标语言)`:

- **目标是中文**: 只有含假名的标签进译名表与翻译器 (`utils/language.py::tag_needs_translation`). 纯汉字标签不送大模型、不写表 (用户手改过的行 `manual` 例外, 刮削时只查表命中就用), 只做 `utils/glyphs.py::to_target_glyphs` (日文新字体折成简体, 再按目标简繁经 zhconv); 纯拉丁字母、数字与符号的标签原样保留. 禁止把纯汉字标签交给大模型: 它会把已是中文的标签改写成近义词. 目标是英文或日文时含汉字、假名或字母的都要翻.
- **字形一致**: 开了标签翻译且目标是中文时 (`HotSettings.tag_glyph_target`), 写库归并 (`align_facets_to_existing`) 与查重只认已是目标字形的写法 (`to_target_glyphs(x) == x`); 比对键会把繁体转简体, 禁止把中文标签归并到日文字形的旧实体.
- **顺序**: VR 词表内的写法不翻; 已是译名表里某行译名 (按比对键) 的原样保留; 其余先按比对键去重, 查表命中直接取译名, 未命中才调翻译器 (字段 `TAGS`, 走译文缓存与并发合并) 并写表.
- **同一原文固定同一译名**: 表命中不看 `use_cache`; 并发写同键只落一行, 后到者读回已有行的译名. 翻译失败或译名不合规 (空、多行、过长) 保留原文、不写表, 结果的 `translation_failed` 含 `tags`.
- **所有权**: `Metadata.tags` 存译文, `raw` 仍是原文; 译名表是译名的唯一来源. 用户在译名表或分类页改译名后, 库里的标签经标签改名 / 合并路径跟着改 (写别名规则, 之后刮削也得新名), 对应行置 `manual`; 重名合并与补救任务带动的改名不改 `manual`, 译名已等于新名的行不动.
- **存量不自动重译**: 重新翻译走现有「重刮并保留译文缓存」, 不新建任务.

## 自定义提示词

`llm.system_prompt` 与 `llm.field_prompts` 覆盖内置提示词, 组装规则集中在 `translator.build_system_prompt`:

- **三段拼接**: system 提示词 = 指令 + 字段说明 + 输出约束. `system_prompt` 只替换指令, `field_prompts[field]` 只替换该字段的说明; 未配置、空串与纯空白等价, 一律回退内置; 无内置说明的字段不追加空段.
- **输出约束不在配置面内**: 「只输出译文本身」恒由 Amane 追加 — 译文写入标量字段, 附加解释会污染元数据.
- **占位符**: 两处都支持 `{target_lang}`, 其余花括号按字面保留 (提示词因此可以包含 JSON 示例).
- **长度上限**: 单条提示词上限 `config.manager.PROMPT_MAX_LENGTH`, 超长在配置校验阶段拒绝.

## 译文缓存

> **规则 (用户 2026-12-17 定): 只有原文变了才更新译文版本 (重新翻译).** 译文缓存是否有效只看「原文 + 目标语言 (+ 字段)」; 提示词变了、模型换了、术语表改了, 都不能让已有译文失效, 也不能触发重译. 表里的提示词 hash 与模型名只是记录 (留痕、可对比), 不参与命中判断 (`TranslationCache.candidates`: 同一原文的候选译文新的在前, 取第一条通过质量检查的; 全不合格才重译). 原文没变、已落库的简介不动. 译文缓存里没有行时再看第二层: 这部片现行的译文记录 (`translation_records`) 里同一字段、输入哈希 (送翻译的原文, 含占位符) 相同, 就是原文没变, 沿用记录里的译文 (过同样的质量检查, 在线时顺手补回缓存行), 不调模型 (`llm/translator.py::prior_translations`, 由 `ScrapeHandler._prior_translations` 按番号读 `LineageStore.current_translations`); 哈希对不上 (原文变了) 或没有记录才算需要模型. **基线**: 缓存和第二层都没有这部片简介的译文记录、库里的简介已是合格的目标语言译文 (去掉人名后不再需要翻译、不重复、过同样的质量检查) 时, 把它当作当前原文 (送翻译的写法) 的译文立为基线, 不调模型 (`ScrapeHandler._translate_plot` + `LLMTranslator.has_known_translation` / `remember_baseline`): 在线时写一条缓存行和一条第二层记录 (模型与来源记「基线：沿用库里已有译文」, `model_basis=baseline`), 离线 / 沙盒只读、不算需要模型; 以后原文哈希和这条基线对不上才重新翻译. 现只做简介 (标题没有这类存量). 用户在界面上手动点「重试翻译」/「重译」(`use_cache=False`) 是用户自己发起的, 照旧强制重译并回写. 不设「按新提示词整体重译」的开关. 离线重算 / 采用 (不允许调模型) 里, 缓存里没有译文的字段保留库里原值, 不写原文, 结果的 `kept_for_model` 记下这些字段.

翻译接在 `aggregate()` 下游, 输入是从 `raw` 重建的**源语言** metadata; 译文从不回写 `raw`. 无缓存时, **全缓存命中 + 配置不变的重刮仍会逐次重新翻译** — 既烧 token, 又因 `temperature>0` 让译文在多次重刮间漂移. `TranslationCache` (`llm/cache.py`) 补上这一层:

- **键 = `(源文本 sha256, 目标语言, 字段, system 提示词 sha256)`**. 不含 number (翻译输出只取决于文本, 系列共用简介天然去重), 含 field (不同字段用不同说明), 含 system 提示词指纹 (实际发给模型的 system 内容变化即失效); 不含 model / temperature.
- **独立 SQLite 文件** (`data_dir/translations.db`), **不纳入主库、不经由 Alembic**: 纯缓存, 仅 `CREATE TABLE IF NOT EXISTS`, 可安全直接删除并在下次自动重建. 现有表的列集合与当前 schema 不符时整表 `DROP` 重建. v1 -> v2 迁移 (`llm/cache.py::_migrate`) 在一个 `BEGIN IMMEDIATE` 事务里建新表、搬行、改名, 中途失败整体回滚, 建表前先清掉上次遗留的半成品 `translations_v2_new`. 迁移时也认回带 v2 列的 `translations_old_*` 表 (老版本代码按列集合不符把 v2 表改名留下的): 行并回缓存、表改名 `translations_recovered_*`. 开发版切回旧代码再切回来, 或开发版数据交给正式版后, 已翻译的缓存不会全库重译; 切换前后各看一次缓存行数即可确认.
- **会话级注入**: `start_app` 创建 → `AppRuntime.translation_cache` → 穿过 `build_handlers` / `build_translator`; 与 `ResourceStore` 同属不随热重载重建的对象, `_rebuild()` 复用同一实例 (修改 LLM 配置不会丢弃缓存).
- **只缓存 LLM 路径**: 中文简繁 (内置 zhconv) 廉价且确定, 不进缓存; 模型返回空也不写, 下次重试.
- **并发合并**: 同一键的并发翻译只发出一次请求, 后到的调用等待并复用其结果. 合并范围包含缓存读取, 否则命中与登记之间仍会各自请求一次; 合并键与缓存键相同, 跨番号的相同文本一并合并. 状态与会话同生命周期 (`llm/coalescer.py::TranslationCoalescer`), 热重载重建 translator 时复用.
- **译文校验**: 乱码、拒答、提示词回显 (译文含提示词里连续 12 字而原文没有)、说明性前后缀 (「译文：」「以下是翻译结果：」「（注：…）」, 原文自带同类写法的不算) 与长度悬殊 (`llm/translator.py::invalid_translation_reason`) 都不算译文: 无效时重问一次, 仍不行记 `INVALID_OUTPUT`、不写缓存、保留原文; 缓存里命中这类旧译文按未命中重译. 重问必须换请求, 同样的请求只会得到同样的输出: 换成 `build_retry_prompts` 的极简提示词 (去掉字段说明, 末尾固定「只输出译文。」, 占位符与参考表说明保留; 模型名含 sakura 且是日文转简体中文时用 Sakura 官方提示词格式) 并把温度调到 `RETRY_TEMPERATURE`. 重问的回显判定按重问的 system 加 user 指令算. 策略标识 `RETRY_STRATEGY` 写进日志、`TranslationFailure.retry` (汇总不按它分组) 与演员简介记录的 `error_retry`; 没有备用翻译模型设置. 温度取 0.7 是为了让重问的输出分布与首次 (服务端默认温度) 明显不同; 若以后重问出现幻译 (译文里有原文没有的内容), 先调低它. 已知限制: 用户自定义的 `system_prompt` 不参与重问提示词, 重问不会沿用它.
- **失败与取消**: 首个请求失败或被取消时后到的调用得到 `None` 并保留原值, 失败不写缓存, 下次刮削重新请求. `use_cache=False` 的并发调用同样复用同一次翻译 (含先到请求的缓存命中), 重译请求只发出一次.

刮削 `use_cache` 的 `trans` 档控制是否读此缓存 (仍回写), 与 `metadata` 档的分工见 [task-system.md](task-system.md); 前端「强制刮削」发 `use_cache=["trans"]`, 即重爬元数据、源文本不变则零 token. 提示词、模型、术语表变了都不需要、也不会让已有译文失效 (见下一条).

## 裁决答复留存 (台账 Q117)

同一部片同样的输入, 大模型两次裁决会有约一成字段选得不同 (标签、简介居多, 把握度仍在 0.55–0.75, 不转人工). 为让重刮结果可复现, 旧 NFO 冲突裁决的答复按输入留存 (`llm/rulings.py`):

- **键 = sha256(模型标识 + 调用参数 + system 提示词 + user 提示词)**. 模型标识是「方式/设置里的模型名」(`call_signature`: `claude_cli/opus`、`<api_type>/<model>`), 调用参数只有 api 方式的接口地址 (两种方式都没设温度等参数). 接口地址可能带凭据 (`user:pass@`、`?key=`): 库里只存去掉这些后的地址 (`redact_url`), 原值只以摘要进键; 不含 api_key. 输入 (各站值、旧 NFO 值)、模型、提示词任一变化, 键随之变化, 自然重判. CLI 的别名 (如 `opus`) 原样进键, 实际作答的具体模型另记 `model_resolved` (取结果里 `modelUsage` 输出最多的那个). 因此别名改指新模型后仍会复用旧答复; 换模型后要重判, 用审核页「重试」或刮削载荷 `readjudicate`.
- **存原文, 每次重新解析**: 改解析规则不必作废留存. 只存能严格解析且不含拒答的答复; 请求失败、空答复、解析不出、含拒答的不存, 下次照常重问.
- **独立 SQLite 文件** (`data_dir/llm_rulings.db`), 不经 Alembic; 属于「项目处理结果」, 只追加不覆盖不删除; 数据管理页归「其他数据」(受保护, 不可清). 以后由数据三层方案的 `lineage.db` 迁入.
- **记录的字段**: 键、模型、`model_resolved`、调用参数、两段提示词的哈希 (不存原文)、提示词模板版本 (`PROMPT_VERSION`, 两段 system 提示词的摘要)、代码版本 (`build_info.code_version`)、请求种类 (`fields` / `identity`)、问到的字段、番号、文件 id、条目 id、任务号、答复原文、时间、`superseded_by`.
- **条目 id**: 裁决发生在写库前, 新片此时没有条目 id; 刮削写库后 `attach_scope_metadata` 给本次记下的各条补上. 审核页重试直接带条目 id.
- **强制重新裁决**: 刮削载荷 `readjudicate=true` 时不读留存, 照常调用模型; 新答复追加一条, 同键旧答复标 `superseded_by` 指向新的 (旧的保留). 新请求失败时旧答复仍是当前那条. 审核页「重试」一律强制重问. 上下文经 `ContextVar` 传递 (`ruling_scope`), 裁决器接口不变.
- **会话级注入**: `start_app` 创建 → `AppRuntime.ruling_store` → `build_handlers` → `build_adjudicator(store=...)`; 热重载复用同一实例.

## 语言判定与简繁

判定逻辑在 `src/amane/utils/language.py`, 服务于「是否需要翻译」的决策, 非通用语言识别:

- **句子级前提**: 标题 / 简介必含假名 → 「含假名」即判日文; 纯汉字日文只出现在词级 (标签 / 人名), 不在翻译范围.
- **简繁不经由 LLM**: 简繁是字形差异而非语言差异, 中文文本交内置 `zhconv.convert`; 转换前用 `issimp` 判断变体, 已是目标变体直接跳过 — 转换对正确繁体并非幂等, 重复转换会改写字形 (如 `干擾` → `幹擾`).
- **词表同步**: `scripts/sync_zhcdict.py` 从 MediaWiki 的 ZhConversion 表更新; 默认只报差异, 写入按 merge 只增不删. `SIMPONLY` / `TRADONLY` 上游已不导出, 保留本地值. 项目修正词条在 `zhconv_overrides.json`, 与代码分离, 更新后无需改代码.
- 仅日↔中、英↔中等**跨语系**才调 LLM (`needs_llm_translation`).

> 判据取字符证据, 不用 ASCII 白名单: 假名判日文, 汉字判中文, 其余含字母的文本走 LLM, 无字母 (数字 / 符号 / emoji) 不翻译. 禁止以 ASCII 白名单判定英文 — 弯引号、破折号与变音字母会落入中文分支, 静默跳过翻译.
>
> 踩坑: 假名区间不得覆盖中点 U+30FB, 中文标题常用它分隔, 覆盖会把中文判成日文而误翻译.

## 本机翻译服务的启停

`src/amane/llm/local_service.py::LocalServiceManager` (进程层 `service_process.py`, 接口 `api/routes/llm_service.py`) 只响应界面操作, 禁止加任何「需要时自动拉起」.

- 命令只来自 `llm.local_service` 配置, 请求体不接受命令或参数; 仅 `llm.base_url` 主机为 127.0.0.1 / localhost / ::1 时可用.
- 服务必须脱离 Amane 进程树 (开发版重启按父进程号杀整棵树): Windows 经 WMI `Win32_Process.Create`, POSIX 用新会话.
- 中止前核对监听端口的进程是配置的可执行文件, 对不上拒绝; 先温和结束再强制, 连子进程.
- 「会用 LLM 的任务」口径取 `sr/gpu_guard.py::llm_task_types`; 状态 `warn_not_running` 驱动前端全局「翻译服务未运行」提示.
- `log_file` 须以 `.log` 结尾、不含 `..`、不在数据目录里; 日志接口在管理关着时 403. Windows 上服务拿当前用户的登录环境 (系统加用户变量, 同双击快捷方式), 不继承 Amane 进程里另设的变量, POSIX 继承. 脚本里的命令行与工作目录只以 base64 传给 PowerShell, 不拼进引号.
