# LLM 能力

> 入口: `src/amane/llm/`. 本文记录 LLM 接入层、dspy 边界, 以及翻译在刮削管线中的位置.
> 配置分层见 [config.md](config.md), 刮削管线见 [task-system.md](task-system.md).

## 端口抽象

翻译经 pydantic-ai 接入上游: `llm/model.py::build_model` 按 `ApiType` (chat / response / anthropic) 构造 `Model`, 与助理、旧 NFO 冲突裁决 (`llm/adjudicator.py`, 配置 `nfo_import`) 共用同一套 provider 映射, 但三者的凭据与配置各自独立 (见 [agent.md](agent.md)). 裁决器的 `try_adjudicate*` 把请求失败返回为 None, 供手动重试区分「失败」与「没把握」; 刮削路径的 `adjudicate*` 仍把失败当作无法判断.

**旧 NFO 冲突不再问大模型 (2026-12-19)**: 旧 NFO 不是可信来源 (用户 12-15 / 12-19), 刮削不再把旧 NFO 与网上结果比谁对: 没有冲突裁决、字段待审、规则定值、演员筛选 / 别名规则 / 打码简介规则 / 多数站的值选项 / 「不是这部」身份裁决 (`conflict_rules`、`actor_final`、`llm/adjudicator.py` 的裁决请求在旧 NFO 路径上均已不用). 旧 NFO 只在网上完全没有值时兜底并把字段来源记为 `local_nfo` (见 data-model.md); 以前留下的待审行在下次刮削 / 离线重算时按新规则结案. 审核页「重试」对旧 NFO 字段待审 = 提交一次不联网的缓存重刮. `nfo_import` 的大模型设置仍给分类去重等别处使用.

- **单轮调用不使用 Agent**: 请求经 `pydantic_ai.direct.model_request` 发出并取 `ModelResponse.text` — 该属性只拼接文本部分, 推理模型写在 `ThinkingPart` 的思维链天然排除; 写进正文的 `<think>` 块由翻译器剥离.
- **传输客户端归属**: 翻译路径自建 `httpx.AsyncClient` (`llm/transport.py`; 超时 60 秒, 代理取 `network.proxy`, 服务在本机时直连) 交给 provider; (fork) 超时只由翻译器重试一次 (共 2 次请求), SDK 不对超时重试, 429 / 5xx / 连接错误的 SDK 退避重试照旧 (`llm/timeout_retry.py`, 覆盖了 SDK 内部方法, 升级 SDK 时看 `tests/llm/test_timeout_retry.py`); 助理不传, 由 pydantic-ai 构造默认客户端.
- **重试由 SDK 按其默认策略承担**: Amane 不配置重试次数与退避. SDK 重试结束后仍失败, 或正文为空时, 翻译器返回 `None` 且不抛出 — 调用方保留原值.
- **兼容端点的响应**由 `llm/tolerant.py` 补齐. 翻译与助理共用该适配.
- **`Translator` 协议**是管线唯一依赖的翻译面, `ScrapeHandler` 仅依赖此协议, 测试可用结构兼容的替代实现.

### 最新型号的写法 (fork)

四处模型设置 (`nfo_import.model`、`agent.model`、`llm.model`、`llm.english_model`) 都接受 `claude-<档>-latest`, 由发请求的一侧换成具体型号: HTTP 接口在 `llm/latest_model.py` 查 Anthropic 的型号列表 (`build_model` 接入, 只限 anthropic 类型), 本机 Claude Code 在 `llm/claude_cli.py` 换成它自己的别名 (所以取决于本机 Claude Code 的版本). 判定函数在 `utils/claude_models.py`, 「同一档」的口径裁决留存与刮削来历共用. 新增模型设置时声明 `x-widget: ModelPicker`, 前端 (`schema-form/fields/model-field.tsx`) 按同一段的 `api_type` / `provider` 决定是否列出这些选项.

### dspy 边界

翻译不使用 dspy: 它依赖 `dspy.configure` **全局状态**, 与 DI / `AppRuntime._rebuild` 冲突, 并引入 litellm / pandas / numpy 使 Docker 部署偏重; 其价值在 prompt 优化、签名化结构抽取与带 metric 的编译式评估, 翻译用不到. 需要上述能力时再作为独立调用路径接入.

## 翻译嵌入点

接入位置在 `ScrapeHandler.handle`: `aggregate()` 之后、`upsert_metadata()` 之前. 翻译是对 `AggregatedMetadata` 文本字段的**就地变换**, 与 image materialize 并列为聚合后的后处理步骤.

- **按条件跳过**: translator 为 `None` (未配置) 或单字段翻译抛异常时保留原值、不阻断刮削 — 与资源物化同款策略.
- **缓存语义不变**: `Metadata.raw` 仍存**源语言**站点快照; 译文是派生值, 写入 `Metadata` 标量字段.
- **独立限速**: LLM 端点用自己的 `AsyncLimiter`, 与站点 host 限速器隔离.
- **覆盖字段**: 由 `llm.translate_fields` 控制, 取值只有标题、简介、标签; `llm.field_prompts` 的键同样只限这三项 (PATCH 拒绝其它值, 加载磁盘配置时剔除); 新增字段须在 `_translate_metadata` 显式列出 (项目禁反射). 系列不翻译, 文件夹名与 NFO 合集用原文.
- **取自旧 NFO 的标题 / 简介不翻译**: 只有网上完全没有值时才取旧 NFO 的值 (落库值与 NFO 一致); 来自旧 NFO 的库内译文不顶替网上原文. 译文含 U+FFFD (截断字节) 或开头是明确拒答 (与裁决共用 `llm/adjudicator.py::is_refusal`) 视为没拿到译文, 记 `invalid_output`, 不写缓存, 旧缓存里的同类译文按未命中重译.
- **标签走译名表**, 不逐字段直译 (见下节).

## 人名保护 (台账 Q139)

模型会把假名人名改成编造的汉字 (水谷あおい→水谷蔚), 或把日文汉字改成简体 (斎藤→斋藤). 演员简介与影片简介翻译因此先建术语表, 再做占位符保护与译后校验 (`llm/term_guard.py` 机制, `handlers/translate_terms.py` 口径):

- **术语表只含人名**: 演员简介 = 本人展示名与不带姓单独写出的名、括号之外写到的汉字或片假名别名 (必需) + 简介里出现的库内其他演员名; 开头的名字读音、本人别名、其他演员别名、2 个汉字的其他演员名可省略 (译文丢了不算改名, 保留则必须原样). 影片简介 = 该片演员与导演 (必需, 填的是片商名的除外) + 这些演员在库里的别名 (可省略; 署名是旧艺名时按别名找, 几位共用时取简介里写到的那一位), 不带姓的名同样必需 (`translate_terms.py::given_name_tokens`、`own_given_names`); 「本名（别名）」的括号写法拆开. 全库匹配的名字至少 3 字或恰为 2 个汉字, 3 字以内的纯片假名名字不参与. (fork) 本片 / 本人的别名 (含去掉称呼的写法: 「実澪さん」→「実澪」) 写在原文括号之外的必须保留, 3 字以内的片假名名与罗马字名也算, 全平假名的要 4 个字以上, 普通词、片商名、类别词不算; 全汉字姓名末尾 2～3 字单独写出的也算; 影片简介另算简介来源页自己写的出演署名 (`source_credits`); 间隔号「・」算词界. 演员简介引号里或行首写着的「名字（平假名读音）」里, 名字必须保留.
- **占位符**: 原文里的人名换成 `⟦T1⟧` 送翻译, 译后还原成原文写法 (字间带一个空格的「水谷 あおい」按原样还原); 简繁转换在还原之前做, 还原的名字不经转换. 原文里有占位符时系统提示词才追加占位符说明 (没有时只带「人名保持原写法」那一句: 提到占位符, 小模型会照抄一个进译文). 匹配带词边界: 片假名名字前后不能紧挨片假名或「ー」, 字母数字名字前后不能紧挨字母数字 (ニック 不命中 テクニック); 2 个字的纯平假名名字前面不能紧挨平假名 (助词与后面跟着称呼的除外), 后面要接得上助词; 平假名名一律排除普通词 (`llm/kana_words.py`), 不限本片演员的全库匹配里 3 个字的仍要词界 (`term_guard.starts_a_word`); 重叠时长名优先; 原文本身带 `⟦` `⟧` 时不替换, 只做译后核对.
- **容错**: 模型把占位符写成 `[T1]`、`【T1】`、`⟦Ｔ１⟧` 也认, 但只认本次范围内的编号; 占位符丢了但译文里直接写出了原样的必需名, 也算通过; 还有没还原的残片就不算. 只作为括号注释出现的名字 (「角色名(演员名)」) 可省略.
- **译后校验与重试**: 必需名字没有原样出现在译文里 (演员简介还有答的不是译文) → 跳过缓存重试一次 → 仍不合格记失败 `names_altered` / `invalid_output`, 不入库. 演员简介记 `failed`; 影片简介保留原文并计入翻译失败字段; 库里已有目标语言的旧简介时 (不管因为什么没拿到译文) 留着旧简介、不用外语原文覆盖 (简介要全是中文), 但**仍把简介记进翻译失败字段并写一条警告日志**, 不静默保留. 判断旧简介「是不是目标语言」之前, 先把这部片的人名 (必需项与别名) 从旧简介里去掉 (否则「木下ひまり饰演…」这种好译文会被误判成需要翻译), 同一句循环重复的坏译文 (`utils/text.py::looks_repetitive`: 同一句出现 3 次以上, 或 400 字节以上且压缩率低于 0.15) 不算可保留. 演员简介重译失败时 (改名、答的不是译文、服务没给出译文), 保留原有的 `ok` 译文, 只在原记录上把 `attempts` 加一并写 `error_kind` (状态仍是 `ok`, **`translated_at` 不变**, 仍是现有译文的生成时间); 前端在 `ok` 且带 `error_kind` 时提示仍显示旧译文; 旧的坏译文要强制重译成功才会更新.
- **片商 / 系列 / 厂牌名不做占位符、不算必需项**: 简介要全是中文, 不能留着片假名片商名. 简介里出现的这类名字只作为参考表写进系统提示词 (`glossary` 参数, 要求写成官方拉丁字母写法或通行写法, 不许音译成汉字, 如マドンナ→玛当劳; 排序去重后进提示词, `overview_prompt_digest(target, glossary)` 含它; 缓存命中不看提示词). 译后轻量检查 (`term_guard.unromanized_glossary`): 参考表里的纯片假名名字没有原样出现、译文又没有任何拉丁字母单词时只记警告日志, 不判失败 (分不清「音译」与「省略」).
- **残留假名: 译不好就保留** (`llm/term_keep.py` 口径, `ScrapeHandler._translate_plot` 执行): 简介译文去掉人名后仍有假名时跳过缓存重译一次 (不足 4 个字的多半是专名: 只在重译的更少时换, 不算漏译; 离线闸门不放行时不重译, 按缓存里那份判定, 与调模型那次重算写回缓存的结论一致). 重译把词译成中文就采用重译 (只有重译漏译的假名总数更多时回退, 按长度不按段数, 不因译法不同回退; 回退时把首译写回翻译缓存, 盖掉重译回写的那份). 重译请求失败或重译改坏了人名时用首译, 此时没有合格的第二份译文, 不记保留. 两次译文都原样留着、且是专有名词才记为保留: 原文里恰好被「」或『』括起来, 并且作为完整的词 (前后不紧挨片假名) 在原文里出现至少 2 次, 含片假名, 至少 5 字, 不是叠词、不带谓语词尾、不与类别表重合、不含常见片假名词根 (`data/katakana_roots.json`, 含任一词根即当常见外来语或其复合词). 判据以原文的正面证据 (括起来且反复出现) 为主, 词根表只是辅助: 常用外来语列不全, 只靠词表排除挡不住表外的词; 宁可少标保留 (照报漏译、交人审), 不把常见词标成保留. 其余 (整句、助词与活用碎片、常用外来语) 是漏译, 只记警告日志. 保留只写进这部片简介的字段取值留痕 (记在落库值上, 套话清理之后仍在简介里的词才记) `field_notes["plot"]` (`kept_original:<词>`、`kept_model:<模型>`, 进第二层 `field_values.steps`; 片与任务由记录自带), 简介被锁时不写; 没有全局词表, 也不用占位符保护.
- **性能**: 匹配先用去空格的子串预筛, 命中的才跑带边界的正则, 编译后的正则按名字缓存 (`term_guard.compiled_term`); 对 7000 个名字建一个演员的术语表约 5 毫秒.
- **审核页「翻译此取值」**: 草稿里没有演员与片商, 按番号取库里这部片的再建术语表.

## 标签类别表

标签先收敛到 JavLibrary 类别表 (`src/amane/data/javlibrary_genres.json`, `kind=attr` 的属性类不算分类), 再走译名表; 唯一的管线是 `handlers/genre_canon.py::GenreCanonService`, 刮削与审核改判 / 重试经 `ScrapeHandler._canonicalize_tags` 调用 (总会运行; 翻译只在 `llm.translate_fields` 含标签且有翻译器时), 补救任务 `GENRE_CANONICALIZE` 按批调用同一组方法 ((fork) 收敛后一个不剩的片不写空, 排离线刮削换站).

- **顺序**: 生成型丢弃 (`parsing/generated_tags.py`, 拼坏的 `X·4P` 拆成 `X` 与 `3P・4P`) → `GenreCanonicalizer` 判定 → 需要翻译的 (未映射、待判、规范名含假名) 收齐后经 `TagTranslator.translate_names` 一次批量翻译 → 译文回过一次判定 (译文已被映射 / 判成属性 / 表外分类的照办) → 最终名字过治理规则 (`resolve_name`, 被屏蔽的不写、别名改走) → 仍未判定的译文记成待审行 → 去重保序. VR 固定写法原样保留. 刮削与补救任务无论有没有翻译器都走前几步, 只有翻译要翻译器且开了标签翻译.
- **映射优先级**: 库里的手动 / 大模型 / 规则判定行 > 内置种子 (`genre_seed.json`) > 库里来源为种子的行与刚记下的待判占位 (可能是旧版本) > 比对键等于某类别名 (日文名、英文名、两种中文显示名、当前显示名; **不含 JavLibrary 机翻名**, 机翻名只在没有改写时等于显示名; 作品页的 JavLibrary 名字经「学到的类别」与作品页别名认出, 见下条). 比对键先折日文新字体. 自动写入不覆盖手动行. 种子与类别表里显示名撞车的写法按日文名核对 (回归测试保证四种目标语言下每个内容类别的显示名判回自己).
- **学到的 JavLibrary 隐藏类别 (Q102)**: JL 作品页会用类别页 (`genres.php`) 不列的隐藏类别. 爬虫把作品页类别链接 `vl_genre.php?g=<代码>` 的 (代码, 名字) 写进 `MediaMetadata.genre_codes` (只进 raw, 名字是当前语言页上的, 默认简中, 其余语言不另取). `GenreCanonService.learn` 在判定前处理: 名字已判成映射 / 属性 / 保留 / VR 写法的不动 (人工、大模型、种子优先); 其余, 代码在内置表里则名字只当该代码的别名, 不在表里就登记进 `learned_genres` (代码、名字、`kind`、`source=javlibrary`、首次番号; 默认内容类, 只有写法 NFKC 后与内置属性类名字 / 属性别名相同才记属性类) 并并入类别表视图 (`GenreCanonicalizer.add_learned`: 简中显示名用作品页名字, 繁中按字形转换, 日 / 英没有名字, 目标语言是日 / 英时回退原标签交翻译, 翻译失败留原标签). 两种都写一条 `genre_mappings` 行 (来源规则、map、理由「JavLibrary 作品页代码」), 覆盖同名的待审行 (规则占位或大模型待审), 所以刮削与 `GENRE_CANONICALIZE` 结果一致; 写库失败只记 warning, 本次仍按类别判. VR 写法 (`is_protected_vr_spelling`) 永远原样保留, 不会被学成类别丢掉. 刮削取 `result.raw["javlibrary"]["genre_codes"]`, `GENRE_CANONICALIZE` 取库里 `raw.javlibrary.genre_codes` (老数据没有这个字段就只用名字). 学到的类别可作人工映射目标、可改显示名 (`/genres/{code}/name`). 目前只有只读接口 `GET /genres/learned`, 类别表面板还没有列表, 并入内置表是人工改 `javlibrary_genres.json`.
- **判定命中来源计数 (Q104)**: `Decision.source` (`HitSource`: table / seed / manual / llm / learned) 由 `GenreCanonService.hit_counts` 按清洗后去重的标签名汇总 (另有 `plain`: VR 等原样保留的写法; 各项之和 = 总数, `hit_llm` 是判定前已有的大模型行, `new_llm` 是本次新判的); `GENRE_CANONICALIZE` 结果带 `hit_*`、`new_llm`、`pending` 与 `miss_rate = (new_llm + pending) / 标签名总数`, 刮削路径在 info 日志 `genre canonicalize hits` 打同样的计数.
- **复合类别名** (`寝取り、寝取られ` 等) 只拆日文名与两种中文显示名; 拆出的部分命中只当建议: 判成待审并带建议类别, 不自动映射.
- **表外分类 (`keep`)** 的规范名按目标语言写: 简中取规范名, 繁中转字形, 日文 / 英文取组内同语言的写法, 没有就保留原名. 手动判 keep 可用 `keep_as` 并入已有的保留组.
- **显示名优先级**: 译名表手动行 (按类别日文名) > 界面改的显示名 (`genre_name_overrides`) > 内置改写 > JavLibrary 原名. 改显示名前用新值试判 (必须判回本类别, 不与别的类别重名、不撞库里不属于本类别的标签, 否则 409; 新名不许含分隔符), 通过后库里只重算属于本类别的影片, NFO 按设置同步.
- **待判 (`review`)**: 不挡流程, 判定前按原名保留为独立分类并列在待审页. 待审行记的是翻译后的名字, 原文挂在 `raw_names`; 列表里同一个标签只出一行, 人工判定写手动行 (连同原文), 对影片生效靠 `GENRE_CANONICALIZE` 的 `tags` 载荷 (同时按原文找影片). 大模型判定沿用 `nfo_import.provider` (`llm/genre_judge.py`): 待判标签以 JSON 数组传入并声明是数据, 过长的名字不送; 判定器每次任务现建、用完关闭; 测试里一律用假判定器.
- **NFO**: 收敛改了标签的影片按 `handlers/nfo_follow.py` 跟上: 用户提交的任务 (载荷 `sync_nfo`, 提交接口默认开) 在 `facet_dedup.sync_nfo` 打开时排 `NFO_FIELD_SYNC`, 程序自动排的只标「需要重写」. 清洗步骤丢掉的生成型标签不从 NFO 删 (与厂牌同名丢掉的不属于生成型, 照删).
- **撤销或改判映射** ((fork), `handlers/genre_revert.py`): 收敛只看影片现有标签, 算不回映射前的原写法; 撤销 (修改记录撤销、`DELETE /genres/mappings`) 和把已判定的映射改判 (`PUT /genres/mappings`) 时按两处依据找回: 收敛任务的改前改后记录 (只认从它起到现有标签每条都接得上的, 重写过就不算), 标签字段当前来源站快照里的原文. 旧 NFO 快照不算依据. 再按改后的判定改标签: 只动这条映射带来的标签, 在线来源仍能得出同一结果的不删, 锁住标签的片不动. 丢成属性类的标签只按改动记录加回.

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

> **规则 (用户 2026-12-17 定): 只有原文变了才更新译文版本 (重新翻译).** 译文缓存是否有效只看「原文 + 目标语言 (+ 字段)」; 提示词变了、模型换了、术语表改了, 都不能让已有译文失效, 也不能触发重译. 表里的提示词 hash 与模型名只是记录 (留痕、可对比), 不参与命中判断 (`TranslationCache.candidates`: 同一原文的候选译文新的在前, 取第一条通过质量检查的; 全不合格才重译). 原文没变、已落库的简介不动. 译文缓存里没有行时再看第二层: 这部片现行的译文记录 (`translation_records`) 里同一字段、输入哈希 (送翻译的原文, 含占位符) 相同, 就是原文没变, 沿用记录里的译文 (过同样的质量检查, 在线时顺手补回缓存行), 不调模型 (`llm/translator.py::prior_translations`, 由 `ScrapeHandler._prior_translations` 按番号读 `LineageStore.current_translations`); 哈希对不上 (原文变了) 或没有记录才算需要模型. **基线**: 缓存和第二层都没有这部片简介的译文记录 (旧缓存行按原文原样或去掉套话后的写法都能认出)、库里的简介已是合格的目标语言译文 (去掉人名后不再需要翻译、不重复、过同样的质量检查)、来源站快照原文不带现在会去掉的套话 (带了说明库里译文连声明一起译, `_source_had_boilerplate`) 时, 把它当作当前原文 (送翻译的写法) 的译文立为基线, 不调模型 (`ScrapeHandler._translate_plot` + `LLMTranslator.has_known_translation` / `remember_baseline`): 在线时写一条缓存行和一条第二层记录 (模型与来源记「基线：沿用库里已有译文」, `model_basis=baseline`), 离线 / 沙盒只读、不算需要模型; 以后原文哈希和这条基线对不上才重新翻译. 现只做简介 (标题没有这类存量). 用户在界面上手动点「重试翻译」/「重译」(`use_cache=False`) 是用户自己发起的, 照旧强制重译并回写. 不设「按新提示词整体重译」的开关. 离线重算 / 采用 (不允许调模型) 里, 缓存里没有译文的字段保留库里原值, 不写原文, 结果的 `kept_for_model` 记下这些字段. 重算与采用对「留库里的简介译文还是换新」必须同口径 (`ScrapeHandler._keep_existing_plot`): 同级的缓存译文比库里译文的记录新 (库里译文之后这份原文又译过, 如调模型的重算写回的) 时照旧采用; 来源站快照带宣传套话时不凭清过的原文相同认定原文没变 (库里译文可能按带套话的原文译), 只认第二层输入哈希 (`_source_plot`); 留下的库内译文同样过 `strip_promo_boilerplate`.

翻译接在 `aggregate()` 下游, 输入是从 `raw` 重建的**源语言** metadata; 译文从不回写 `raw`. 无缓存时, **全缓存命中 + 配置不变的重刮仍会逐次重新翻译** — 既烧 token, 又因 `temperature>0` 让译文在多次重刮间漂移. `TranslationCache` (`llm/cache.py`) 补上这一层:

- **键 = `(源文本 sha256, 目标语言, 字段, system 提示词 sha256)`**. 不含 number (翻译输出只取决于文本, 系列共用简介天然去重), 含 field (不同字段用不同说明), 含实际发给模型的 system 提示词的指纹; 不含 temperature.
- **独立 SQLite 文件** (`data_dir/translations.db`), **不纳入主库、不经由 Alembic**: 纯缓存, 仅 `CREATE TABLE IF NOT EXISTS`, 可安全直接删除并在下次自动重建. 现有表的列集合与当前 schema 不符时整表 `DROP` 重建. v1 -> v2 迁移 (`llm/cache.py::_migrate`) 在一个 `BEGIN IMMEDIATE` 事务里建新表、搬行、改名, 中途失败整体回滚, 建表前先清掉上次遗留的半成品 `translations_v2_new`. 迁移时也认回带 v2 列的 `translations_old_*` 表 (老版本代码按列集合不符把 v2 表改名留下的): 行并回缓存、表改名 `translations_recovered_*`. 开发版切回旧代码再切回来, 或开发版数据交给正式版后, 已翻译的缓存不会全库重译; 切换前后各看一次缓存行数即可确认.
- **会话级注入**: `start_app` 创建 → `AppRuntime.translation_cache` → 穿过 `build_handlers` / `build_translator`; 与 `ResourceStore` 同属不随热重载重建的对象, `_rebuild()` 复用同一实例 (修改 LLM 配置不会丢弃缓存).
- **只缓存 LLM 路径**: 中文简繁 (内置 zhconv) 廉价且确定, 不进缓存; 模型返回空也不写, 下次重试.
- **并发合并**: 同一键的并发翻译只发出一次请求, 后到的调用等待并复用其结果. 合并范围包含缓存读取, 否则命中与登记之间仍会各自请求一次; 合并键与缓存键相同, 跨番号的相同文本一并合并. 状态与会话同生命周期 (`llm/coalescer.py::TranslationCoalescer`), 热重载重建 translator 时复用.
- **译文校验**: 乱码、拒答、提示词回显 (译文含提示词里连续 12 字而原文没有)、说明性前后缀 (「译文：」「以下是翻译结果：」「（注：…）」, 原文自带同类写法的不算)、长度悬殊、目标是中文却一个汉字都没有、目标不是日文而原文的假名留下一半以上 (原文至少 20 个假名才按比例判) (`llm/translator.py::invalid_translation_reason`)、标题与简介去掉空白与标点后和带假名的原文一样 (多短都算, `echoes_source`; 名字与标签不按这条判; 两个例外, 原样返回算合格: 原文本来就是中文、只夹少量假名的 (`utils/language.py::is_chinese_with_kana`); 日文演员简介的假名全在本人名字、别名里的 (`keeping_names`, `only_names_have_kana`: 先去掉不含假名的方括号、【】段, 再去整处出现的名字 (一两个假名的短别名不算) 和只含 ASCII 的圆括号, 剩下的不能有假名或拉丁字母) 都不算译文: 无效时重问一次, 仍不行记 `INVALID_OUTPUT`、不写缓存、保留原文; 缓存里命中这类旧译文按未命中重译. 重问必须换请求, 同样的请求只会得到同样的输出: 换成 `build_retry_prompts` 的极简提示词 (去掉字段说明, 末尾固定「只输出译文。」, 占位符与参考表说明保留; 模型名含 sakura 且是日文转简体中文时用 Sakura 官方提示词格式) 并把温度调到 `RETRY_TEMPERATURE`. 重问的回显判定按重问的 system 加 user 指令算. 策略标识 `RETRY_STRATEGY` 写进日志、`TranslationFailure.retry` (汇总不按它分组) 与演员简介记录的 `error_retry`. 备用型号见下一条; (fork) 罗马字原文 (没有假名与汉字) 按 `llm.english_model` 改送另一个模型 (`LLMTranslator._model_for`, 缓存与记录记实际模型, 404 冷却按模型分开); 两种模型不来回切换 (本机服务一次只载一个, 攒成一批再切): 主模型优先, 英译请求等主模型空闲一段时间再统一切过去, 切过去后先做完排着的英译 (`llm/model_switch.py`), 调模型的重算把简介是英文的片排到最后. 温度取 0.7 是为了让重问的输出分布与首次 (服务端默认温度) 明显不同; 若以后重问出现幻译 (译文里有原文没有的内容), 先调低它. 已知限制: 用户自定义的 `system_prompt` 不参与重问提示词, 重问不会沿用它.
- **备用型号 (fork)** (`llm.fallback_model`, 判定在 `llm/fallback.py`): 拒答、内容审核拦截、型号不存在时不做同型号重试; 过载、5xx、超时先做完原有的一次重试; 空答、截断、问法链走完仍不合格, 以及调用方判出名字没保住 (`asking_backup`), 都用备用型号重问. 备用从第一种问法起, 第一问与主用第一次问逐字相同, 只问备用一轮问法链. 有备用时输出被截断直接换备用, 不做同型号重试. 一轮处理 (`translating_for`: 一部片 / 一位演员) 里发给备用的逐字相同请求只发一次; 备用已为这段原文答出过译文时, 调用方不再强制问它 (`can_ask_backup`). 记录写的型号是**被采用**的那次答复的型号. 「上一版」查不到更低版本时按没有备用处理 (离线闸门不放行时不查型号列表). 额度、限流、连不上、密钥、请求过大、本机服务 404 (等模型起来) 不换. 备用答出的不记失败, 缓存与译文记录记备用型号. 缓存里备用作答记在旁表 `translation_fallbacks` (主键同译文表), 没有给译文表加列: 旧版代码按列集合认表, 多一列会把缓存表改名另建, 退回旧版要整库重译. 第二层 `translation_records` 是追加列 `fallback_from`. 应用里由 `app/runtime.py::build_hot_translator` 传备用型号, 换备用的调用记进 `llm_calls` (主用写设置里的写法), 任务结果的说明是「改用备用型号 N 次（备用答出 M 次）」, 任务详情页显示. 旁表靠缓存表上的触发器跟着清: 缓存行被改写或删除 (含退回旧版后旧代码改写) 时旁表行一并删掉.
- **拒答 (fork)**: 判定在 `utils/refusal.py::is_translation_refusal` (中英文, 只认整段就是拒答的短句; 角色台词「对不起, 我不能……」不算), 翻译器、缓存、第二层记录与「未翻译」判定 (`db/plot_translation.py`) 共用. 库里已写进的拒答按没翻译处理, 由规则重算与重译机制重做, 锁定的不动.
- **系列种类判定遇拒答或报错 (fork)** (`llm/series_kind.py`, `handlers/series_classify.py`): 请求失败、答复拒答或格式不对时整批作废, 这些作品按正片显示、理由记「待大模型判定」、规则版本记 0, 下次分类再问; 大模型明确答拿不准的同样按正片、版本 0, 理由记「大模型拿不准」. 这两种与把握度不够的都计入任务结果的 `kind_unsure`.
- **不合格排队尾重译 (fork, 用户 2026-12-22 定)**: 简介问过模型仍改了人名、夹着漏译的日文或不是译文时, 把只重译的刮削排到队列最后 (不沿用库里的旧译文), 最多 3 次 (`handlers/translation_retry.py`; 调模型且自动采用的离线重算也排). sakura 系模型译日文简介 (影片、演员) 时, 三段拼接的 system 提示词会带坏译文: 首问用官方格式, 之后按译文缓存里各问法的时间轮换 (`llm/ask_style.py`); 自定义了提示词的照发. 发出前把占位符换成真人样子的替身名, 每次再问换一个 (`llm/stand_in.py`)、片商名与影片简介里固定译错的词换成译得对的写法 (`llm/plot_words.py`), 答复换回占位符; 缓存与译文记录只见占位符写法, 改这两处不会让已有译文重译, 要跳过译文缓存重刮. 结论写在 `ScrapeResult.plot_outcome`; 连续不合格时 worker 只暂缓这类任务 (`scheduler/translation_hold.py`). 服务不可用时留着库里的中文简介并同样排队尾; 简介仍是原文的由自动重译负责, 见 [task-system.md](task-system.md).
- **维基简介里的模板报错 (fork)**: 同一归一函数去掉中文维基消歧义模板的「参数所指定的目标页面不存在」及其候选名单; 快照原文不改, 旧译文按清理后文本的哈希对不上, 自然重出.
- **译文与简介里的字符实体 (fork)**: 长文本落库归一 (`utils/text.py::normalize_long_text`) 先把全角写坏的数字实体 (`＆#9825;`) 归成半角再解码; 译者返回值里原文没有的实体、以及任何全角写坏的实体当场解码 (原文本来带的半角实体照留). 存量现行简介里的残留由启动时的一次性步骤直接解码写回 (`handlers/translation_rejudge.py::repair_plot_entities`, 记 `translation-entities-1`), 不重译、不依赖模型; 锁定的简介不动; 候选先用 SQL 筛, 写之前在同一事务里核对简介没变 (不等规则重跑, 不覆盖别处刚写的).
- **译后检查 (fork)** (`llm/translation_check.py`), 影片简介、演员简介、一句话介绍共用, 接在译文校验之后, 分两档. **必须重译** (不采用, 当场换问法): 占位符残留、原文没有的 HTML 实体、页面样式代码、坏日期、原文没有的年份 / 日期 / 年龄、长原文漏掉一半以上句子、整句日文没译. **可先用但要再试** (采用, 记 `quality:…`, 排队尾再试, 最多 3 次, 取毛病最少的一次): 年龄或年份丢失、名字丢失或被改写、零散假名词; 演员简介另查开头读音被换成原文没有的汉字或拉丁字母 (重试用尽时程序换回原文读音)、多出「日语：」之类标签. 日文专有名词、书名号引号里的内容原样保留不算毛病. (fork) 年份、日期、年龄之外的数字另查: 原文的数 (3 起) 在译文里没了归可先用再试 (`number_lost`), 译文多出原文推不出的两位以上阿拉伯数字归必须重译 (`number_invented`); 「24時間」「180度」「100点」「半ば」69 式等惯用写法两边都不算. 中文里夹的日文段以图标分隔时不要求句号.
- **问法阶梯 (fork)**: 现有提示词 → 极简提示词 → 按句子分段 (每段 3~4 句) 分别译再拼 (`llm/segments.py`, 超过 4 句才分). 排队重试的任务按已试次数从后面的问法开始 (`llm/translator.py::asking_from`). 最后一种 (`dates_held`, 仅简介且原文有年月日): 逐句译, 合格的句子留下, 不合格的那句把年月日换成占位符重问, 回来原样换回 (`llm/date_hold.py`). 演员简介不合格的记录在 `error_retry` 记下走到过的最新问法 (`LATEST_STRATEGY`); 以后加了新问法, 队列空闲时自动再排一次 (`scheduler/auto_retranslate.py`), 每种问法只排一次. 原文笔误「8月3月」在译后检查里按 8月3日 认.
- **存量重判 (fork)** (`handlers/translation_rejudge.py`): 启动后跑一次, 只把检查不过的现行译文排队尾重译, 合格的一字不动, 重译不比旧的好就留旧的; 同时给「清理过文字而断掉」的译文记录补接替记录 (`lineage/translation_link.py`). 检查规则再改时换 `REJUDGE_ID`. 演员简介的语言判定改过时不重跑整库: `LANGUAGE_ID` 那一步只把没有译文、现判语言变了或被判「答的不是译文」的记录排队重译. 没译成的一句话介绍同一步清零次数重看; 只是一个名字的 (`parsing/bio_text.py::intro_tagline`) 记 `skipped`, 不送模型.
- **失败与取消**: 首个请求失败或被取消时后到的调用得到 `None` 并保留原值, 失败不写缓存, 下次刮削重新请求. `use_cache=False` 的并发调用同样复用同一次翻译 (含先到请求的缓存命中), 重译请求只发出一次.
- **后端在等条件时留队 (fork)**: 服务没起或模型不在列表时 (`llm/availability.py`), 纯翻译任务与只重做翻译的刮削任务 (含手动重译) 不认领, 恢复后接着做; 撞上故障的那一个任务照常记失败. 名称中文版任务含不用模型的步骤, 不留队. 锁定或本次不写的字段不把原文发给模型.

刮削 `use_cache` 的 `trans` 档控制是否读此缓存 (仍回写), 与 `metadata` 档的分工见 [task-system.md](task-system.md); 前端「强制刮削」发 `use_cache=["trans"]`, 即重爬元数据、源文本不变则零 token. 提示词、模型、术语表变了都不需要、也不会让已有译文失效 (见下一条).

## 裁决答复留存 (台账 Q117)

同一部片同样的输入, 大模型两次裁决会有约一成字段选得不同 (标签、简介居多, 把握度仍在 0.55–0.75, 不转人工). 为让重刮结果可复现, 旧 NFO 冲突裁决的答复按输入留存 (`llm/rulings.py`):

- **键 = sha256(模型标识 + 调用参数 + system 提示词 + user 提示词)**. 模型标识是「方式/设置里的模型名」(`call_signature`: `claude_cli/opus`、`<api_type>/<model>`), 调用参数只有 api 方式的接口地址 (两种方式都没设温度等参数). 接口地址可能带凭据 (`user:pass@`、`?key=`): 库里只存去掉这些后的地址 (`redact_url`), 原值只以摘要进键; 不含 api_key. 输入 (各站值、旧 NFO 值)、提示词任一变化, 键随之变化, 自然重判; 换模型时只有换档或换成别家模型才重判, 同一档 Claude 的型号升级沿用旧答复 (`RulingStore.get_same_line`). 设置里的写法原样进键, 实际作答的具体模型另记 `model_resolved` (取结果里 `modelUsage` 输出最多的那个). 型号升级后要重判, 用审核页「重试」或刮削载荷 `readjudicate`.
- **存原文, 每次重新解析**: 改解析规则不必作废留存. 只存能严格解析且不含拒答的答复; 请求失败、空答复、解析不出、含拒答的不存, 下次照常重问.
- **独立 SQLite 文件** (`data_dir/llm_rulings.db`), 不经 Alembic; 属于「项目处理结果」, 只追加不覆盖; 只删拒答与没作答的答复: 复用时通不过这次检查的当场删 (解析不了、少答的只是不沿用), 以前记下的第一次打开时备份后清一次 (`PRAGMA user_version`; 清理出错整批回滚、下次再清); 「数据」页归「其他数据」(受保护, 不可清). 以后由数据三层方案的 `lineage.db` 迁入.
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
- `log_file` 须以 `.log` 结尾、不含 `..`、不在数据目录里; 日志接口在管理关着时 403. Windows 上服务拿当前用户的登录环境 (系统加用户变量, 同双击快捷方式), 不继承 Amane 进程里另设的变量, POSIX 继承. 脚本里的命令行与工作目录只以 base64 传给 PowerShell, 不拼进引号. (fork) Windows 上服务日志经转写进程按大小轮转 (`amane/log_relay.py`, 50 MB x 3); 打包版没有单独的解释器, 由主程序带 `--log-relay <日志>` 再起一个进程 (`scripts/pyinstaller_entry.py`), 这个进程在服务运行期间占着程序文件, 覆盖升级前要先停翻译服务.
