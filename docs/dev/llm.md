# LLM 能力

> 入口: `src/amane/llm/`. 本文记录 LLM 接入层、dspy 边界, 以及翻译在刮削管线中的位置.
> 配置分层见 [config.md](config.md), 刮削管线见 [task-system.md](task-system.md).

## 端口抽象

翻译经 pydantic-ai 接入上游: `llm/model.py::build_model` 按 `ApiType` (chat / response / anthropic) 构造 `Model`, 与助理、旧 NFO 冲突裁决 (`llm/adjudicator.py`, 配置 `nfo_import`) 共用同一套 provider 映射, 但三者的凭据与配置各自独立 (见 [agent.md](agent.md)). 裁决器的 `try_adjudicate*` 把请求失败返回为 None, 供手动重试区分「失败」与「没把握」; 刮削路径的 `adjudicate*` 仍把失败当作无法判断.

- **单轮调用不使用 Agent**: 请求经 `pydantic_ai.direct.model_request` 发出并取 `ModelResponse.text` — 该属性只拼接文本部分, 推理模型写在 `ThinkingPart` 的思维链天然排除; 写进正文的 `<think>` 块由翻译器剥离.
- **传输客户端归属**: 翻译路径自建 `httpx.AsyncClient` (超时 60 秒, 代理取 `network.proxy`) 交给 provider; 助理不传, 由 pydantic-ai 构造默认客户端.
- **重试由 SDK 按其默认策略承担**: Amane 不配置重试次数与退避. SDK 重试结束后仍失败, 或正文为空时, 翻译器返回 `None` 且不抛出 — 调用方保留原值.
- **非标准响应由 `llm/tolerant.py` 处理**: 中转站与国内厂商常在必需字段返回 `null`, pydantic-ai 会在校验或累加参数增量时抛错并中断整个 run. 补齐规范默认值, 只填写不改写; Anthropic 的 SDK 接受这些字段为 `null`, 无需处理. 只改非流式响应: 流式 chunk 不经校验, 且规范里 `id` 只在首个增量出现, 逐 chunk 补 id 会覆盖服务端已给出的 id, 并让同批多个调用撞成同一个.
- **`Translator` 协议**是管线唯一依赖的翻译面, `ScrapeHandler` 仅依赖此协议, 测试可用结构兼容的替代实现.

### dspy 边界

翻译不使用 dspy: 它依赖 `dspy.configure` **全局状态**, 与 DI / `AppRuntime._rebuild` 冲突, 并引入 litellm / pandas / numpy 使 Docker 部署偏重; 其价值在 prompt 优化、签名化结构抽取与带 metric 的编译式评估, 翻译用不到. 需要上述能力时再作为独立调用路径接入.

## 翻译嵌入点

接入位置在 `ScrapeHandler.handle`: `aggregate()` 之后、`upsert_metadata()` 之前. 翻译是对 `AggregatedMetadata` 文本字段的**就地变换**, 与 image materialize 并列为聚合后的后处理步骤.

- **按条件跳过**: translator 为 `None` (未配置) 或单字段翻译抛异常时保留原值、不阻断刮削 — 与资源物化同款策略.
- **缓存语义不变**: `Metadata.raw` 仍存**源语言**站点快照; 译文是派生值, 写入 `Metadata` 标量字段.
- **独立限速**: LLM 端点用自己的 `AsyncLimiter`, 与站点 host 限速器隔离.
- **覆盖字段**: 由 `llm.translate_fields` 控制, 取值只有标题、简介、标签; `llm.field_prompts` 的键同样只限这三项 (PATCH 拒绝其它值, 加载磁盘配置时剔除); 新增字段须在 `_translate_metadata` 显式列出 (项目禁反射). 系列不翻译, 文件夹名与 NFO 合集用原文.
- **取自旧 NFO 的标题不翻译**: 落库值须与 `nfo_field_reviews` 记的 NFO 值一致. 译文含 U+FFFD (截断字节) 视为没拿到译文, 不写缓存, 旧缓存里的同类译文按未命中重译.
- **标签走译名表**, 不逐字段直译 (见下节).

## 标签类别表

标签先收敛到 JavLibrary 类别表 (`src/amane/data/javlibrary_genres.json`, `kind=attr` 的属性类不算分类), 再走译名表; 唯一的管线是 `handlers/genre_canon.py::GenreCanonService`, 刮削与审核改判 / 重试经 `ScrapeHandler._canonicalize_tags` 调用 (总会运行; 翻译只在 `llm.translate_fields` 含标签且有翻译器时), 补救任务 `GENRE_CANONICALIZE` 按批调用同一组方法.

- **顺序**: 生成型丢弃 (`parsing/generated_tags.py`, 拼坏的 `X·4P` 拆成 `X` 与 `3P・4P`) → `GenreCanonicalizer` 判定 → 需要翻译的 (未映射、待判、规范名含假名) 收齐后经 `TagTranslator.translate_names` 一次批量翻译 → 译文回过一次判定 (译文已被映射 / 判成属性 / 表外分类的照办) → 最终名字过治理规则 (`resolve_name`, 被屏蔽的不写、别名改走) → 仍未判定的译文记成待审行 → 去重保序. VR 固定写法原样保留. 刮削与补救任务无论有没有翻译器都走前几步, 只有翻译要翻译器且开了标签翻译.
- **映射优先级**: 库里的手动 / 大模型 / 规则判定行 > 内置种子 (`genre_seed.json`) > 库里来源为种子的行与刚记下的待判占位 (可能是旧版本) > 比对键等于某类别名 (日文名、英文名、两种中文显示名、当前显示名; **不含 JavLibrary 机翻名**, 机翻名只在没有改写时等于显示名). 比对键先折日文新字体. 自动写入不覆盖手动行. 种子与类别表里显示名撞车的写法按日文名核对 (回归测试保证四种目标语言下每个内容类别的显示名判回自己).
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

翻译接在 `aggregate()` 下游, 输入是从 `raw` 重建的**源语言** metadata; 译文从不回写 `raw`. 无缓存时, **全缓存命中 + 配置不变的重刮仍会逐次重新翻译** — 既烧 token, 又因 `temperature>0` 让译文在多次重刮间漂移. `TranslationCache` (`llm/cache.py`) 补上这一层:

- **键 = `(源文本 sha256, 目标语言, 字段, system 提示词 sha256)`**. 不含 number (翻译输出只取决于文本, 系列共用简介天然去重), 含 field (不同字段用不同说明), 含 system 提示词指纹 (实际发给模型的 system 内容变化即失效); 不含 model / temperature.
- **独立 SQLite 文件** (`data_dir/translations.db`), **不纳入主库、不经由 Alembic**: 纯缓存, 仅 `CREATE TABLE IF NOT EXISTS`, 可安全直接删除并在下次自动重建. 现有表的列集合与当前 schema 不符时整表 `DROP` 重建.
- **会话级注入**: `start_app` 创建 → `AppRuntime.translation_cache` → 穿过 `build_handlers` / `build_translator`; 与 `ResourceStore` 同属不随热重载重建的对象, `_rebuild()` 复用同一实例 (修改 LLM 配置不会丢弃缓存).
- **只缓存 LLM 路径**: 中文简繁 (内置 zhconv) 廉价且确定, 不进缓存; 模型返回空也不写, 下次重试.
- **并发合并**: 同一键的并发翻译只发出一次请求, 后到的调用等待并复用其结果. 合并范围包含缓存读取, 否则命中与登记之间仍会各自请求一次; 合并键与缓存键相同, 跨番号的相同文本一并合并. 状态与会话同生命周期 (`llm/coalescer.py::TranslationCoalescer`), 热重载重建 translator 时复用.
- **失败与取消**: 首个请求失败或被取消时后到的调用得到 `None` 并保留原值, 失败不写缓存, 下次刮削重新请求. `use_cache=False` 的并发调用同样复用同一次翻译 (含先到请求的缓存命中), 重译请求只发出一次.

刮削 `use_cache` 的 `trans` 档控制是否读此缓存 (仍回写), 与 `metadata` 档的分工见 [task-system.md](task-system.md); 前端「强制刮削」发 `use_cache=["trans"]`, 即重爬元数据、源文本不变则零 token. 换模型后想重译可直接删除 `translations.db` (model 不在键里); 修改提示词不需要删缓存 (指纹已在键中).

## 语言判定与简繁

判定逻辑在 `src/amane/utils/language.py`, 服务于「是否需要翻译」的决策, 非通用语言识别:

- **句子级前提**: 标题 / 简介必含假名 → 「含假名」即判日文; 纯汉字日文只出现在词级 (标签 / 人名), 不在翻译范围.
- **简繁不经由 LLM**: 简繁是字形差异而非语言差异, 中文文本交内置 `zhconv.convert`; 转换前用 `issimp` 判断变体, 已是目标变体直接跳过 — 转换对正确繁体并非幂等, 重复转换会改写字形 (如 `干擾` → `幹擾`).
- **词表同步**: `scripts/sync_zhcdict.py` 从 MediaWiki 的 ZhConversion 表更新; 默认只报差异, 写入按 merge 只增不删. `SIMPONLY` / `TRADONLY` 上游已不导出, 保留本地值. 项目修正词条在 `zhconv_overrides.json`, 与代码分离, 更新后无需改代码.
- 仅日↔中、英↔中等**跨语系**才调 LLM (`needs_llm_translation`).

> 判据取字符证据, 不用 ASCII 白名单: 假名判日文, 汉字判中文, 其余含字母的文本走 LLM, 无字母 (数字 / 符号 / emoji) 不翻译. 禁止以 ASCII 白名单判定英文 — 弯引号、破折号与变音字母会落入中文分支, 静默跳过翻译.
>
> 踩坑: 假名区间不得覆盖中点 U+30FB, 中文标题常用它分隔, 覆盖会把中文判成日文而误翻译.
