# 名称中文版

(fork) 演员 / 系列 / 片商 / 厂牌名与片名多一层中文版, **只用于界面显示和写 NFO**. 刮削、查重、片商映射、系列补全、演员资料、身份判定等按名字查找或比对的地方一律用原名; 原名与它的取值规则、库里的键都不变. 代码在 `src/amane/localized_names/`, 生成任务 `handlers/name_localize.py`, 接口 `api/routes/localized_names.py`, 设置 `HotSettings.name_zh`.

## 存储

- 主库 `localized_names` (`db/localized_name_models.py`): 每个 (种类, 原名, 简 / 繁) 一行当前值, 按原名摘要 (`rules.source_key`) 定位, 不挂外键. 改名、合并不迁移: 新原名重新生成, 旧原名的行留着不用. 片商 / 厂牌 / 系列用的是影片字段里的名字, 不是分类实体.
- 第二层: 每次真有变化的写入在 `lineage.db` 的 `localized_name_records` 追加一行 (`records.py`, 含删除); 依据 (来源写法、对照表摘要、提示词摘要、失败原因) 存在行的 `evidence`.

## 取值

顺序 手动 > 公认 > 字形 > 机翻 (`generate.decide`), 高的不被低的覆盖 (写入时 `save_localized_names` 在写锁内再按 `ORIGIN_RANK` 比一次现值, 机翻进行中手动填的值保留):

- **公认** 只给演员, 且只在名字含假名时用: MDCx 演员对照表 (`sources.load_mdcx`, 只按日文列精确匹配, 每 7 天更新, 下载失败用旧文件) 与维基 (`sources.wiki_labels`, 快照里按语言记的 `name_labels`, 且快照日文标签必须等于展示名) 各算一个来源, 折叠后同一写法至少 `min_sources` 个来源才采用 (`rules.agree`). 维基快照要重抓才有按语言的标签: `POST /localized-names/refresh-wiki`.
- **字形**: 不含假名的名字 (括号里的假名也算) 按 `utils/glyphs.to_target_glyphs` 转; 名字含汉字时公认与字形不同也用字形, 公认写法记进依据.
- **机翻** 走 LLM 翻译器的 `translate_name` (片名走 `translate`), 只在定时时段 (`cron` + `machine_minutes`) 或手动「立即生成」时跑, 按 `llm.max_concurrency` 路同时请求, 一条一个请求 (合并成一个请求会丢行). 部分本地模型 (Sakura 的 Ollama 模板) 丢弃系统提示词, `NAME_HINTS` 只是辅助, 能否采用以 `check_machine_output` 的校验为准; 不合格记失败, 最多 3 次.
- 规则不再给值的字形行由生成任务删掉 (`Decision.drop`, 删除时在写锁内比来历, 只删现值仍不高于字形的行); 公认行不因某一轮缺来源而删, 也不送机翻、不被机翻结果覆盖或清空.
- 新名字的手动 / 公认 / 字形由 `NameLocalizeAuto` (`app/bootstrap.py` 挂的后台循环) 几分钟内补上, 不等定时.

## 使用

- NFO: `nfo.nfo_view` 按字段设置 (`nfo_*`) 换出写盘用的 `Metadata` 副本, `handlers/file.py`、`nfo_field_sync.py`、`outputs_stale_check.py` 共用同一口径; 副本里图片 / 预告片外链按种类取舍 (`media/nfo_obtained.py`): 复制进库路径的 (`Library.copy_resources` 或整理覆盖) 一个不写, 只下载的 (`scraping.download_resources`) 只留拿到的 (有资源行且不是占位图), 库里的地址不变; 整理在图片落盘后才取副本, 过期检查按各行所在库的 `copy_resources`; 片名写中文时 `originaltitle` 写原名; 演员写中文时头像推送 (`actor_push.py`) 也按同一名字找人. 文件夹名与路径模板不读中文版.
- 搜索: 片库关键词、演员与分类名的搜索额外匹配中文版 (`repos/localized_names.py::localized_match`).
- 界面: `web/src/lib/localized-names.ts` 一次取齐四种名字的表, 片名按需合批查; 链接、筛选参数仍用 id / 原名. 接入点 (标 `(fork)`): `FacetBadge`、海报卡片、片库表格、演员卡片 / 表格 / 详情页头、分类表格 / 标签云 / 详情页头、影片详情片名; 手动改名在详情页头 (`components/localized-names/`).
