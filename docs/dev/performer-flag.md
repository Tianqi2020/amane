# 变性/伪娘类演员标记

标记可能含「变性/伪娘类演员」(变性人 / 伪娘 / 女装男性, 日文 ニューハーフ / 男の娘 / 女装子) 的影片与演员, 片库里提示依据并可筛选. **只标记, 不删片、不弃置、不改文件.** 代码在 `src/amane/performer_flag/`, 数据库 / 接口 / 任务各只加一处接入点 (标 `(fork)`).

## 来源与限速

| 来源 | 取什么 | 怎么取 |
|------|--------|--------|
| av-somurie (`main.av-somurie.xyz`) | 演员分类 (含別名, 竿／玉) 与文章 (出演作品: 正文里的 DMM cid / 【番号】; 文章所属顶层分类「ニューハーフ」「女装・男の娘」) | WordPress 公开接口 `wp-json/wp/v2`; 全量一次约 60 个请求, 之后用 `modified_after` 游标只取改过的 |
| NHpedia (`seesaawiki.jp/nhpedia`, EUC-JP) | 演员页: 名前栏 (別名)、竿・玉 栏、首段定义句 (类别依据)、作品 (FANZA cid / MGS 品番) | robots 禁 `/l/` 等一览页, 所以名单取自首页的 50 音索引 (`/d/<名>` 链接), 再逐页取演员页, 每次最多 `nhpedia_pages_per_run` 页 |
| DMM 原始类目 | 影片自己的类目 (ニューハーフ / 女装・男の娘 / アナルセックス（男の娘）) | 不请求: 读 `metadata.raw` 里 DMM / r18dev / wayback_dmm 站的快照 `tags` |
| r18dev 本机库 | 与名字同名的演员的署名作品 (共同番号、「两源互证」) | 只读查询 (`performer_flag/r18.py`), 没配置 r18dev 时只用库内作品 |

取页走 `crawlers/host_gate.paced`: 同一主机串行, 本模块的请求相邻间隔不小于 10 秒. 门是按主机共用的. 例外是 seesaawiki.jp (NHpedia): 这个主机按发出时刻限速, 不看本模块给的 10 秒, 与 sougouwiki 等来源合计, 每个 IP 相邻两次发出至少隔 5 秒. 代理池给它配了几个出口时, 本模块固定走直连, 不换出口; 直连在休息时不发, 按被限流停下. 不开浏览器、不用过盾服务. 每个请求只发一次 (`max_attempts=1`, 网络栈对 408 / 503 / 504 / 连接错误的默认退避重试在这里关掉); 遇到 403 / 429 / 503 / 408 / 504 / 挑战页 / 请求错误立即停整个同步, 记 warning 与结果里的 `stopped`, 不重试; 已写入的保留. 404 (演员页被删) 与 WordPress 页码越界 (400) 不算停.

## 证据等级

- **片级确认**: DMM 原始类目含目标类目; 或影片番号在名单来源的作品里, 且该来源条目的演员与影片的网上署名对得上 / 该条目只有一位演员.
- **疑似** (只对影片): 片里有被判确认的名字, 但片本身没有上一条的硬证据; 本片若是 r18dev 里同名 *别的人* 的作品 (见下「同名分人」), 只算只同名.
- **演员确认**: 名字 (或别名) 与名单来源某演员相等 (`match_key`), 且来源作品番号与该名字的出演番号 (库内片 + r18dev 同名署名作品) 至少一部相同; 或 r18dev 同名演员署名作品 >= 3 部且 >= 60% 带上述类目 (与名单来源同名, 两源互证).
- **只同名**: 名字相同但共同作品不够确认. 单名 (纯假名不超过 3 字或纯罗马字)、r18dev 里同名别人的作品、库内没有一部片这样署名的别名都不提示 (`prompted = false`), 只在「只同名」筛选里出现.

「网上署名」: 片有官方署名 (DMM / r18dev / MGS / 片商官网, 演员表非空) 时只认官方署名里的名字, 没有才认任一非旧 NFO 的站 (Q178: 旧 NFO 不算). 只有 javbus 这类众包站列出、官方没有的名字不当证据, 只在依据里记「未证实署名」. 带括号的署名先拆成主名与括号别名再各自比对; 括号里也可能是剧中角色名, 所以只在括号里出现过的名字要与它跟的主名在演员库里是同一个人才算署名 (`judge._credited_names`). r18dev 同名的人很多, 按 actress id 分开, 只认作品与库内署名作品有交集的那几位 (锚定到同一个人), 锚定不到就不用这路证据. 只同名要不要提示, 影片看本片真正写的那个写法是不是单名 (判断前先做 NFKC). 证据按名字走, 不按演员记录整体走: 演员的别名被并错人时, 只有真正对上名单的写法算数, 别的写法不沾光 (`judge.py`).

「同名分人」(`judge.person_split`): 判定先按名字做 (`_judge_name`), 再汇总到演员、传到影片. 同名的不同人只能靠 r18dev 的 actress id 分开, 所以「哪些片是同名别人的」是名字自己的属性, 不管名字是靠「名单作品 ∩ 库内作品」「名单作品 ∩ r18dev 锚定作品」还是「两源互证」判的确认, 都一样算: r18dev 里同名的各位中, 作品与名单列出的番号对得上或互证达标的是名单那位 (proven); 作品几乎都不带类目的, 零星重合不算对得上 (`_listed_works`: 多人合集同台, 或 DMM 把合集署名挂错编号); 有 proven 时其余各位 (作品少但带类目比例达标的小号除外) 是别人; 认不出 proven 时只把「署名作品 >= 3 部却几乎不带类目」的当别人, 其余拿不准的不降级. 别人的作品番号减去 proven 的作品与名单列出的番号, 库里这些片署名即使对上也只算只同名, 不提示. 没有 r18dev 数据时分不出人, 确认名字的其它片都是疑似.

## 类别

枚举 `PerformerCategory`: `newhalf` (变性人) / `otokonoko` (伪娘) / `crossdresser` (女装男性) / `crossdress_any` (伪娘或女装男性, DMM 类目只到这一级) / `unknown` (类别未知). 取舍顺序 (`categories.resolve`): NHpedia 定义句里的词 > av-somurie 该演员文章所属顶层分类的多数 (「女装・男の娘」再看标题里男の娘 / 女装子哪个多) > DMM 类目; 几个来源矛盾时都列出并标「来源不一致」. 每条依据存来源原文 (`CategoryBasis.text`), 映射表只在 `categories.py`, 改映射后重算即可. 影片类别 = 片自身 DMM 类目 ∪ 片中被标记演员的类别.

## 存储

- 名单来源 (第一层原始数据): 数据目录下 `performer-lists.db` (`performer_flag/store.py`, 不经 Alembic): 演员条目、作品 (来源不再给出的标 `removed_at`, 不删)、NHpedia 页面队列、同步游标与运行记录. 抓取时间与首次出现时间都记.
- 判定结果 (派生, 随时可由来源重算): 主库 `movie_performer_flags` / `actor_performer_flags` (`db/performer_flag_models.py`), 每个对象一行, 重算整行替换; 随影片 / 演员删除 (`cascade_delete_metadata` 等显式删, 生产库另有 FK 级联).

## 任务与重算

`PERFORMER_FLAG_SYNC` (`handlers/performer_flag_sync.py`): 同步已启用的来源, 完成后另排一条 `PERFORMER_FLAG_RECOMPUTE` (本任务不算标记). 入口: `POST /api/performer-flag/sync` (设置页「立即同步」, 已有同类任务时 409)、`performer_flag/auto.py` 的后台循环 (`auto_sync` 开着时按 `sync_interval_days` 到期入队; NHpedia 还有没取过的页就隔一天再取一批; 上次同步没做完 (`partial` / `failed`) 也隔一天再来). 被挡时一条都没拿到记 `failed`, 不更新上次成功时间; 拿到一部分记 `partial`. av-somurie 的分类接口第 1 页回 400 / 404、回的不是列表、或给出的演员少于库里现有的 `av_somurie_min_kept_ratio` (默认一半) 时, 这个来源整个不做 (不翻文章、不动游标、不标移除), 记 `failed` 并记进任务问题, 其它来源照常; 全量对账重新见到的出处少于已登记的同一比例时不标移除, 记 `partial`, 下次再对账.

`PERFORMER_FLAG_RECOMPUTE`: 只用已存的名单重算 (一律全量, 局部重算会与全量结果来回跳). 影片 / 演员刮削保存后与改演员别名后只在数据目录记一个「待重算」标记文件 (`performer-flag-pending`; 写失败只记 warning, 不让改别名的事务回滚); `performer_flag/auto.py` 的循环每分钟看一次, 有标记且距上次排重算已过 `recompute_min_interval_minutes` 才排一条 (优先级 -2, 放零散任务组; 已有排队中的就不另建). 有刮削在排队或运行时先不排, 最多等 `recompute_max_wait_hours` (默认 72) 小时. 排队时不清标记: 重算任务拿到重算锁、读数据之前才认领 (清) 标记, 失败或被取消时写回, 排队中被取消 / 跳过的任务不会吞掉变动. 功能从关变开时记一次标记. 重算锁按事件循环各一把, 同步后的重算与刮削后的重算不会交错. 功能关闭时已排队的重算标「已跳过」不算失败, 标记留着.

名单来源库记历史: 来源不再给出的演员 / 作品标 `removed_at` (判定不再用); 演员条目内容变化时旧内容追加进 `list_actor_history`; av-somurie 增量拿不到文章被删, 每 8 次同步做一次全量对账; NHpedia 索引里消失的页面标 `gone`. `GET /api/performer-flag/status` 给来源与标记计数.

## 接口与界面

- 列表 / 详情的影片与演员响应带 `performer_flag` (级别、类别、依据; 不提示的不带).
- 片库筛选: `performer_flag=confirmed|suspected|name_only|any` (any = 有提示的确认 + 疑似 + 会提示的只同名; 只选类别不选等级时同样只要会提示的; 按筛选查询时不提示的「只同名」片卡也带标记与依据) 与 `performer_category=` (可重复; 三类各自精确匹配, `crossdress_any` 兜底项同时命中伪娘 / 女装男性, `unknown` 命中类别未知). 过滤在 `performer_flag/filters.py`, 经 `db/repos/metadata.py::_metadata_filter_conditions` 的一个子查询接入.
- 界面类别名一律中文 (变性人 / 伪娘 / 女装男性 / 伪娘或女装男性 / 类别未知); 来源上的日文原文放在依据里. 提示组件 `web/src/components/media/performer-flag-hint.tsx`.
- 设置 `performer_flag` (启用 / 来源开关 / 定时同步 / 同步间隔 / NHpedia 每批页数与复查间隔 / av-somurie 缩水门槛).
