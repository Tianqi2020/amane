# 爬虫

> 入口: `src/amane/crawlers/`. 本文记录爬虫架构、HTTP 层、限速与新爬虫接入.
> 测试约定见 [crawler-testing.md](crawler-testing.md). 默认路由与站点覆盖见 [content-routes.md](content-routes.md). 外部影片来源见 [plugins.md](plugins.md).

## 架构

```
CrawlerFactory (缓存实例)
  ├── Crawler 子类 (影片, sites/ + registry): _search / _scrape (或 override fetch)
  ├── ActorCrawler 子类 (演员, actor/ + actor_registry): fetch
  └── 插件来源 provider (按来源 ID 延迟创建)
        └── HttpClient → WebClient → RateLimiters
```

外部影片插件在同一个 `CrawlerFactory` 中按来源 ID 延迟创建: 插件返回的 provider 经适配后满足影片爬虫的 `fetch()` 协议, 统一进入聚合、限速、HTTP 记录和站点结果摘要. 第三方来源 ID 规则见 [plugins.md](plugins.md).

爬虫异步并发安全. `SiteConfig` 在构造期注入, `__init__` 内合并 profile 默认与用户配置, 子类直接使用 `self.base_url` / `self.cookies` (请求侧的站点 cookie 见「HTTP 层」); 实例可缓存, 仅配置变化时重建工厂.

- 演员站与影片站共用 HttpClient / 限速; 实现位于 `crawlers/actor/`, 只注册 `actor_registry` (可以不在影片 `registry`). **双料站**指同一 `SiteName` 在影片 / 演员注册表各有一个类并共用 `site_config`; 不允许在 `site_roles` 中手写双料名单. 两个类的入口主机可以不同 (theporndb 影片走 REST 主机、演员走 GraphQL 主机), 两边的入口主机都必须限速.
- gFriends 额外依赖 `data_dir` (Filetree 索引缓存与 ETag 记录) 与 `actor_scraping.gfriends_repo`. 校验或下载失败时沿用旧索引并在退避间隔内不重发请求, 上游不可达时不允许每个演员各触发一次超时; ETag 必须随索引一起写, 索引没写成却更新 ETag, 下一次比对会误判为未变化.
- **能力声明**位于 `CrawlerProfile`: 演员爬虫必须显式给出 `capabilities` (`ACTOR_PROFILE` / `ACTOR_IMAGE`) 与 `genders`; 影片爬虫空 `capabilities` 视为 `film_metadata`. 行为开关一律写在 `traits` (取值见 `SourceTrait`), 与「来源提供什么」分开: `needs_partial` 表示依赖前序聚合结果, 排在第二段执行; `multi_language` 表示消费 `FetchOptions.language`; `uses_file_hash` 表示刮削前需要文件指纹 (扫描不读取文件内容); `rescue` 表示兜底来源, 不进字段链, 只在聚合第三段按需请求 (见「兜底来源」). `site_roles` 只从两个注册表推导配置 schema 用的站点列表 (档案序 = 注册序); 聚合引擎只对声明 `multi_language` 的站点展开 `(site, lang)` 节点. Handler 按 `Actor.gender` 对 `profile().genders` 裁站, 见 [task-system.md](task-system.md). 影片来源的这些声明经 `CrawlerProfile.to_descriptor()` 进入来源目录, 刮削只读目录, 不读实例的 profile; 演员来源不进入目录.

## 影片出演者

`MediaMetadata.actors` 是 `list[FilmActor]` (`name` + `gender`); 站点级 raw 快照与旧形态经 validator 收成 `gender=unknown`. 名字在 `FilmActor` 与 `ActorMetadata` 构造时收成落库取值 (`parsing/actor_name.py::normalize_actor_name`): 去掉尾部无码注记, 再按空白切段, 只在拼音文字姓名的名与姓之间保留空格 (前一段是拼音文字且后一段以字母开头; 东亚姓名与「Miu Aikawa 2世」这类后接东亚后缀的拼音文字姓名按段各自判定). 两个模型同一口径, 影片出演名与演员档案名才落到同一个实体上. 名单语义能判定性别时爬虫必须写出 `female` / `male`, 栏位无法判定则保持 `unknown`. 聚合锁定与落库填空见 [data-model.md](data-model.md).

## 演员来源的身份线索

`ActorMetadata` 的 `current_name` (来源认为的最新艺名)、作品列表 (`film_numbers` 番号; minnano 只给标题, 记 `film_titles`)、`films_complete` (页面是否列全; 默认假, 分页、截断或没认出分页栏都按没列全, javdb 要认出分页栏且没有「下一頁」才算列全)、`films_oldest` (留下来的作品里最早的日期, 截断后按留下的算)、`fetched_at` 只进 `Actor.raw` 快照, 不参与聚合标量; 演员刮削处理 (`handlers/actor_scrape.py`) 读它们做身份核对 (规则见 task-system.md ACTOR_SCRAPE), 查到同名的另一个人时该站结果不用. 采信之后的改名与并入见 [task-system.md](task-system.md) ACTOR_SCRAPE. 只提供名字的来源 (sougouwiki) 注册在演员来源最后, 默认限速约每 3 秒一次, 地址里的名字按 `euc_jis_2004` 编码 (编不出的异体字先换常用字再试), 页面同样按它解码, 且不使用站内搜索. 作品行除「日期 番号」外还认「日期 FC2 PPV 编号」, 记成库内 FC2 写法 `FC2-<id>`; 「日期 番号」后直接接列表 (不换行) 的页面每个列表项算一行 (`_body_lines`).

**javdatabase 演员来源** (`actor/sites/javdatabase.py`, 与影片兜底来源同一 `SiteName`, 注册在现有演员来源之后, 只声明 `ACTOR_PROFILE`, `genders` = 女优): 演员页 `https://www.javdatabase.com/idols/<罗马字小写连字符>/` (西洋姓名序, 如 `yua-mikami`), 不存在 404. 取日文名 (`<b>JP:</b>`, 作为 `name`, 罗马字名进 `aliases`; 没有 JP 行时 `name` 是罗马字)、生日 (`DOB`)、三围 (`Measurements: 85-57-88`)、罩杯、身高、作品卡片的番号 (`film_numbers`, 大写, 广告卡片是外站链接不收) 与其中最早的发售日 (`films_oldest`). 站点分页 (`?ipage=N`, 每页约 18 张, 最新在前), 只取第一页: 没有「下一页」且数量不少于标题「Censored JAV Movies (N)」时 `films_complete` 为真, 否则为假 (如三上悠亜 368 部只取到 18 部). 出道日 (`Debut`) 没有对应字段、出生地是英文, 都不取. **按名字检索的限制 (实测)**: 站内检索 `/?s=` 只认罗马字, 日文名 (`三上悠亜`) 查不到任何结果, REST (`/wp-json/wp/v2/idols`) 要登录 (401), 站内没有按日文名的筛选; 因此**含日文的查找名不发请求直接返回 `None`**, 只有罗马字名 (演员库里有罗马字别名时) 能命中. 罗马字名先按名字拼地址直取 (原序、两个词时再反序, 最多 2 次), 都 404 再用检索结果里的演员卡片 (名字词集相等且唯一, 同名多人返回 `None`, 不回退首条), 取到的页面 `h1` 名字 (含 JP 名之外的罗马字) 必须与查找名按词集相等才采用; 一次查找最多 4 次请求. `request_key` 把姓名序不同的写法折成同一个请求. **头像不做**: 页面总给 `/idolimages/full/<slug>.webp`, 但没有头像的演员该地址 302 到通用占位图 `unknown.webp` (200, 6 KB), 不额外请求区分不了, 所以不声明 `ACTOR_IMAGE`. 连通性探测打 `/idols/`; 与影片来源共用主机门.

**avwiki_perfect 演员来源** (`actor/sites/avwiki_perfect.py`, AV女優パーフェクトWiki = `https://seesaawiki.jp/av_video/`, 与影片兜底来源同一 `SiteName` `avwiki_perfect`, 注意不是 `avwiki` 即 av-wiki.net; 注册在 javdatabase 之后, 只声明 `ACTOR_PROFILE`, `genders` = 女优): 演员页 `/av_video/d/<艺名>` (页名按 `euc_jis_2004` 编码, 与 sougouwiki 共用 `crawlers/seesaawiki.py::encode_page_name`: 编不出的异体字先换常用字, 仍编不出不发请求), 不存在 404. 页面是 EUC-JP; 「<名>」プロフィール 小节是两列表格: 名前 / ふりがな / おっぱい (「Fカップ」→ `cup`) / スリーサイズ (「89-57-85」) / 身長 (「161cm」) / 生年月日 (「2002-10-29」, 有的页没有) / 社交帐号, 未知项写「―」 (当没有). 「名前」必须与查找名按 `is_same_name` 相同才算命中; 没有プロフィール表的页 (厂牌页、系列页、404 页) 不当演员. 作品: 之后各小节 (FANZA 动画 / FANZA 素人动画 / MGS 动画 / ...) 的 `IMG/ID | TITLE/ACTRESS/DATE` 表, 第一格是品番, MGS 全码 (`843KOJA-072`) 原样, FANZA cid (`mdbk00444` / `h_1711nmdz00004`) 转成库里写法 (`MDBK-444` / `NMDZ-004`), 按规范番号去重, 新的在前, 最多 200 个, `films_oldest` 取留下的作品最早配信日; 页面没有分页或总数标记, 条目由编辑者录入, 无从判断是否列全, **一律 `films_complete = False`**. 头像 (页上的 `pics.dmm.co.jp/mono/actjpgs/…` 图) 未验证是否都存在, 不声明 `ACTOR_IMAGE`; 别名页 / 跳转页没有实测到, 不处理. 与 sougouwiki 两个来源共用 seesaawiki.jp 主机门 (`host_gate.SEESAAWIKI_HOST`, 最小间隔 3 秒), 取页统一走 `crawlers/seesaawiki.py::get_wiki_html`; 站点默认设置直连 (`use_proxy=False`, 约每 5 秒一次). **站内检索与列表页被 robots.txt 禁止** (`Disallow: /*search?`、`/*/l/`、`/wiki/` 等), 本来源与影片来源都只取 `/d/` 页.

## 片商与发行商

`studio` 是片商 (メーカー), `publisher` 是发行商 (レーベル); DMM 侧即 メーカー 与 レーベル 两栏. 集团旗下的多个厂牌站必须按作品写出真实发行商 (faleno.jp 兼发 maryGOLD / JimmyScandal), 不允许用站点名或集团名顶替.

## Crawler 基类

`crawlers/base.py::Crawler` 是 Template Method: 公开 `fetch()` (负责日志; HTTP / 拦截失败冒泡 `SourceError`), 子类实现 `_search` (番号 → URL) 与 `_scrape` (URL → `MediaMetadata`); 特殊源可直接 override `fetch()`. `_search` 交出的地址只服务取详情, 与面向用户的 `source_url` 是两回事: 后者必须是浏览器可读的详情页, 没有可读页面的来源不给链接, 不退回接口地址. `profile()` 类方法给出内置来源 ID / `base_url` / 能力与性别 / 可选 cookies 与限速 URL; `__init__` 在 `profile()` 之后自动合并配置, 子类不得再次调用. 外部来源不要求继承 `Crawler`, 契约见 [plugins.md](plugins.md).

## 番号路由

片商专属站 (giga / prestige / mgstage / faleno / dahlia / deeps / gloryquest / nagae / waap / mousouzoku / aurora) 只卖自家厂牌, 对每部片都查只会换来 404 或检索落空 (90 分钟日志里 8000+ 次白发请求). 机制三层:

- **前缀表**: `CrawlerProfile.number_prefixes` 是内置表 (`None` = 通用站, 不路由); 数据在 `crawlers/number_prefix_data.py`, 是离线导出的数据文件, 不手改. 来源: mgstage = 站点商品目录三份 sitemap (去掉开头数字段 `200GANA-` 后取字母部分); prestige = `/api/sku/sitemap` 的 `deliveryItemId` (剥离同捆特典前缀后); giga = 本机 r18dev 库里 maker=GIGA 的 dvd_id / content_id 前缀; faleno / dahlia = 站点 WP REST `/wp-json/wp/v2/works?per_page=100&_fields=slug` 分页导出的全部 slug 前缀 (导出日期 2026-12-09; faleno 1443 条含 JimmyScandal / FLN* 系列, dahlia 536 条; 只在对方站出现 1 次的前缀不收); deeps / gloryquest / nagae / waap / mousouzoku / aurora = 同一份 r18dev 库 (导出日期 2026-12-09) 里片商归属该站的 dvd_id 字母前缀, 只收「该前缀 80% 以上属于该片商且不少于 3 部」的前缀, 其中 3 字母及以下的前缀 (两字母与泛用短前缀如 AA / TT / HIT / GOD) 须 95% 以上属于该集团才收, 多片商共用的前缀 (KK / SS / MAD / AVOP 等) 不收; 被这条移出的前缀 (gloryquest 14 个, waap 26 个, mousouzoku 8 个) 用户可经站点设置 `extra_number_prefixes` 补; r18dev 只收 DMM, 看不到 mgstage 独卖的素人系, 与这些系列同名的前缀即使在 r18dev 里 100% 属于该集团也不收 (mousouzoku 去掉 GANA: 省略 `200` 的 `GANA-xxxx` 会被识别成有码片, 收进表就会去妄想族取同号的另一部); waap = ワープエンタテインメント / ドリームチケット / NON / 光夜蝶 / WAAPサロン 五个片商, mousouzoku = 片商名含「/妄想族」「/エマニエル」及 AVS collector’s、素人ホイホイ 系的片商, aurora = オーロラプロジェクト・アネックス; 更新表要重新导出整份, 并用开发库影片与任务结果回放核对「片商归属该站的影片, 其番号前缀仍被路由到该站」(漏掉数须为 0), 同时统计「前缀落在该站表内的影片数」估算新增请求量.
- **判定**: `Crawler.accepts(query)` (默认恒真). 前缀 = 番号去掉开头数字段后的整段字母 (`MI` 不匹配 `MIDE`), 在内置表 ∪ 站点设置 `extra_number_prefixes` 内为真; `extra_number_prefixes` 的 `re:` 项对整个大写番号 `re.search`. 站点设置 `route_by_number=False` 恒真 (旧行为). prestige 先剥离同捆特典前缀 (`TKTABW-125` 按 `ABW`). official 本就按系列前缀 / 前序 studio 路由, 其 `accepts` = 能解析出厂商官网, 只为在引擎处跳过时省掉每部一条的 search miss 日志.
- **执行**: 引擎在每段发请求前 (`_drop_unrouted`) 对有 `accepts` 的来源判定, 返回假的节点记成已处理的空结果, 与「来源不可用」同一语义: 不进 `failed` / `sites_queried`, 不调用 `invoke_source`, 不写站点结果. 已有该来源快照的节点照常复用, 不受路由影响. 插件来源没有 `accepts` 时一律参与. 没有「手动指定单站」的入口 (来源只由类型路由决定), 要无视路由就关掉该站的 `route_by_number`.
- **兜底放行** (Q103): 前缀表是离线导出的, 新厂牌不在表内会静默漏刮. 所有来源都没有可用结果、番号取得出前缀、且已查询的站至少有一个给出确定的「没有」(含 r18dev 这类本地库, 它断网时也会答没有, 所以这只排除「全是网络类错误」, 不证明网络通)(`not_found` / `no_usable_metadata`, 全是网络 / 过盾 / 年龄验证类错误时不放行) 时, 引擎对被前缀跳过的专属站 (`routes_by_prefix()` 为真, 站点设置 `fallback_route` 默认开) 再试一轮 (只一轮, 各站限流照旧). 放行结果必须用 `number_match` 核对番号, 不是同一部的丢弃并记 warning; 只来自兜底站的结果记成身份存疑 (`identity_disputes`, 维度 `fallback_route`), 进待审. 统计字段: `skipped_by_prefix` / `fallback_sites` / `fallback_hits`, 站点结果 `fallback_route`. 前缀表可用 `scripts/refresh_number_prefixes.py` 重新生成.

## 兜底来源 (第三段)

下架片 (DMM 搜不到) 与缺关键字段的片, 靠网页存档里的官方页面兜底. 来源声明 `SourceTrait.RESCUE`, 由 `aggregate/engine.py` 在前两段与字段装配结束后作为**第三段**执行 (`_guarded_rescue` / `_collect_rescue` / `_adopt_rescue`); 它们不在字段链上 (`aggregate()` 建图前把 `rescue_sites` 从各字段的站点顺序里去掉, 链上没有未处理节点, 不会中断任何字段), 它们由设置 `scraping.rescue_routes[类型]` 单独配置 (默认有码 `wayback_dmm → wayback_official → avwiki → sougouwiki_film → minnano_film → avbase → javdatabase → avwiki_perfect`, 素人只有 `avwiki_perfect`; 不放进 `content_routes`, 因为配置只存差值, 用户改过任一类路由就会整份落盘, 新默认站不会自动带上); 路由里写了带 `RESCUE` 特性的站时也被挪到第三段. 与 main 的「前缀路由兜底放行」(`fallback_route` / `_fallback_round`) 无关. 触发、身份核对与补值规则见 [task-system.md](task-system.md); 纯函数在 `aggregate/rescue.py`.

- **`CrawlerProfile.rescue_fields`** (`None` = 全部字段) 经 `SourceDescriptor.rescue_fields` 输出: 兜底站只补这些字段. avbase 声明 `RESCUE` 且只补 `actors` (男优 note 为「男優」标 MALE, 其余 unknown). `crawlers/site_roles.py::RESCUE_SOURCE_IDS` 是内置兜底站集合.
- **`ArchiveRef`** (`crawlers/models.py`, `MediaMetadata.archive`): 存档来源产出时记 `service` / `url` (存档页网址, 不带 `id_`) / `original_url` / `archived_at` (ISO 8601 UTC); `source_url` 改为存档页网址. 旧快照没有该键. 存档里没有快照时抛 `SourceError(NOT_FOUND)`, 引擎不把它记成失败站.
- **`wayback_dmm`** (`sites/wayback_dmm.py`): 现行 DMM 页面是 dt / dd 与 GraphQL, 存档里的 2017-2020 年旧页是服务端渲染的表格 (`td.nw` 标签 + 值单元格), 单独解析: 标题、简介、配信開始日 (`release_digital`) 与商品発売日 (`release_physical`)、収録時間、出演者、監督、シリーズ、メーカー、レーベル、ジャンル、封面 / 剧照地址 (指向 `pics.dmm.co.jp`, 可能已撤, 撤掉的由图片下载的占位图识别过滤). 网址由 `DmmCrawler.archive_urls` 按检索同一口径的 cid 规则拼出: 配信页 (数字五位零填充) 在前, 通販 DVD 页 (三位) 在后; 每部最多 2 次可用性查询 + 1 次取页. 页面品番必须与网址里的 cid 一致 (存档的 200 也可能是年龄确认页).
- **`wayback_official`** (`sites/wayback_official.py`): 网址映射复用 `official` 的番号前缀与片商别名表 (别名取前序聚合的片商), 解析复用 `OfficialCrawler.parse_detail_page`; 另加 KMP (km-produce.com, 站方目前打不开): `https://www.km-produce.com/works/<前缀小写>-<数字>`, 前缀表 `crawlers/kmp_prefix_data.py` (本机 r18dev, KMP 占比 >= 80% 且 >= 3 部, <= 3 个字母且 < 95% 的不收; 用户可经站点设置 `extra_number_prefixes` 补充). 每部 1 次可用性查询 + 1 次取页; MARRION / unfinished 的网址带系列目录, 要 CDX 前缀查询, 暂不做.
- **取页** (`crawlers/archive.py`): 先 `https://archive.org/wayback/available?url=<精确网址>` 查有没有 HTTP 200 的快照, 有才取 `https://web.archive.org/web/<timestamp>id_/<原网址>` (`id_` 是存档时的原始字节, 不带工具栏). 编码按 `charset` 声明解, 声明缺失或对不上依次试 UTF-8 / EUC-JP / CP932. `accepts` 只放行有码 (或未分类) 且拆得出番号的请求; 其余不发任何请求.
- **限速与出口**: 站点默认设置 `use_proxy=False` (直连, 不走日本出口) 与 `rate_limit=0.25` (每 4 秒一次); 同一出站通道上存档请求另有一个门 (`ArchiveGate`: 串行 + 最小间隔 4 秒, 查可用性与取页共用计时), 并发 1. 5xx 的退避沿用 `WebClient` 的重试. **429 在门内处理** (`archive._gated`): 存档请求以 `fail_fast_statuses={429}` 发出, 不走 `WebClient` 的通用重试 (2 秒 / 5 秒的短退避对限速无用, 连着 429 仍是 429; 其它站的通用重试不受影响), 失败里带 `Retry-After` (`RequestFailure.retry_after`, `net/http.py::parse_retry_after`); 持门 (别的存档请求不能插队) 等 `Retry-After` 秒 (没有该头 30 秒, `RATE_LIMIT_DEFAULT_WAIT` / `RATE_LIMIT_MAX_WAIT` 为 60 秒) 后重试一次, 仍 429 按 `rate_limited` 失败. **熔断**: `Retry-After` 超过 60 秒 (等不起, 不重试) 或重试后仍 429 时, 门记冷却 (取 `Retry-After`, 没有 60 秒, 封顶 1 小时), 冷却期内排队中的与新来的存档请求都不再发出, 直接 `SourceError(RATE_LIMITED, detail="cooldown")`, `rescue_report` 记 `failed` / `cooldown`. **排队**: 门前排队的时间记进当前上下文的 `QueueClock` (`crawlers/queue_clock.py`), 且存档请求排一次队最长 `GATE_QUEUE_LIMIT` (600 秒)、一个取回任务累计排队最长 `QUEUE_TOTAL_LIMIT` (900 秒), 超了放弃这次请求 (`SourceError(TIMEOUT, detail="queue_timeout")`, 请求没发出). 上限只由 `_gated` 传入; `host_gate.paced` 的主机门不设上限 (它们的调用点接不住这个 `SourceError`), 只记排队时间.

- **`avwiki`** (`sites/avwiki.py`): `https://av-wiki.net/<番号小写>/` (如 `tsta-123`), 站内页面是服务端渲染的 `dl.dltable`: メーカー → `studio`, レーベル → `publisher`, AV女優名 → 演员 (性别未知), 配信開始日 → `release` 与 `release_digital`, FANZA品番 → `external_id`; 封面经 DMM 图床规则给候选 (先去掉 `?f=webp`). 页面上的メーカー品番必须与查询番号相等, 404 / 解析不出 / 番号不等一律 `NOT_FOUND`. 默认直连, 每 5 秒一次.
- **`sougouwiki_film`** (`sites/sougouwiki_film.py`, 与演员来源 `sougouwiki` 是两个来源): 只用 `https://seesaawiki.jp/w/sougouwiki/`, 页名按 EUC-JP 编码. 有参照演员 (非男优) 时取演员页, 页内作品列表 (日期 / 番号 / 标题 / 出演者) 里必须列出本次番号才命中; 没有时取厂牌页 (参照的发行商, 其次片商), 经号段表 (前缀格 rowspan) 找到号段子页, 再在表里找该番号 (列按表头识别). 每部最多 3 次请求, 进程内缓存 1 小时 (`clear_cache()`). 番号行带「※出演順」时演员顺序即出演顺序; 出演栏「?」= 没有演员. 产出标题 / 发售日 / 演员 (性别未知). 与演员来源共用 `crawlers/host_gate.py` 的主机门 (seesaawiki.jp 最小间隔 3 秒, 按 web client 与主机跨任务共享). 偏离: 没有从括号里提取 `studio` / `label` (只会回写参照里已有的值). 默认直连, 每 5 秒一次.
- **`minnano_film`** (`sites/minnano_film.py`, 与演员来源 `minnano` 是两个来源): 只在参照里有演员名时请求. 经演员来源的检索 (`MinnanoActorCrawler.search_hits`, 返回全部同名候选) 找女优页, **女优页作品卡片外链里的 cid / MGS 品番转成规范番号后与查询番号相等才算命中**, 同名候选里只用列出了本番号的那一个; 再取作品页 (prof-table: 作品名 / 品番 / 発売日 / メーカー / レーベル / 出演者 / 収録時間 / 監督, 简介取 `p.wiki` 并去掉「品番XXXで楽しむ」结尾句), 作品页品番再核对一次. 每部最多 3 次请求 (搜索 + 女优页 + 作品页), 额度不够时用女优页行数据兜底. 限制: 女优页只有「おすすめ」卡片带外链品番, 命中率受它限制. 出演者链接 `actor\d+.html` 标男优 (这个地址形态未实测). 用工厂给的标准客户端 (`needs_browser=False`), 遇盾照客户端已有机制, 不另写熔断; 与演员来源共用主机门 (最小间隔 6 秒). 默认每 6 秒一次.

- **`javdatabase`** (`sites/javdatabase.py`, 与演员来源 `javdatabase` 是同一 `SiteName` 的双料站, 影片类追加在默认兜底路由 avbase 之后): 主要给 DMM 已搜不到的下架片补封面, 其次发售日与片长. 地址 `https://www.javdatabase.com/movies/<番号小写带横杠>/` (如 `rctd-072`; 站内检索 `/?s=rctd072` 对无横线写法查不到, 所以由番号拆「字母 + 数字」自己拼地址, 不用检索); 不存在 404 (标题「Page Not Found」) 返回 `None`, 取不到答复 (超时 / 5xx / 拦截) 才冒泡. 页面无 JSON-LD, 是 `<p class="mb-1"><b>标签: </b>值</p>` 行: `DVD ID` (页面自报番号, 必须与查询番号 `is_same_number` 相等) / `Content ID` (DMM cid → `external_id`) / `Release Date` → `release` / `Runtime` (「136  (HD: 136) min.」取首个整数) / `Studio` / `Director` / `JAV Series`. 封面是站内镜像: `thumb_urls` = `/covers/full/<目录>/<cid>pl.webp` (800 像素宽的 pl 图), `poster_urls` = `/covers/thumb/<目录>/<cid>ps.webp` (只有 147x200 的小图, 够兜底但画质低); DMM 下架后站内图仍可取 (2026-12-15 实测 8 个命中片的封面全部 200, 63 到 137 KB), 文件名含 now_printing / noimage / unknown 的地址不收. **全站只有英文** (标题是机翻, 人名是罗马字且西洋姓名序, 括号写法的名字还会被拆坏, 如「Myuu (Myuu Matsume」), 所以产出**不带 `actors`** (罗马字名单与参照里的日文名单必然完全不相交, 会被 `judge_rescue` 当演员冲突丢掉本来对的页面), `rescue_fields` 只声明 发售日 / 片长 / 封面 (标题、片商、导演、系列仍留在快照里但不用来补空字段). **同号旧片误命中**: 站内同一个番号可能是另一部旧片, 实测 MIDV-023 的页面是 2010-02-18 的 Graffiti Japan 旧片 (cid `48midv00023`), 现行 MIDV-023 是另一部. 防线两层: (1) 本来源在前序聚合结果 (`query.partial_result`) 有发售日 (`release` / `release_physical` / `release_digital` 任一) 时, 页面发售日与**所有**参照日期都相差超过 366 天 (`DATE_TOLERANCE_DAYS`) 就拒收返回 `None`; 配信与实体版差几周都在容差内, 同号旧片差好几年; (2) 没有参照日期时页面无从自证, 本来源放过, 由引擎兜底身份核对 (`judge_rescue`: 至少两个维度与参照一致、无冲突) 兜底, 没有参照时该核对本身就记 `no_reference` 不采用. 没有给出「按番号前缀年代」的规则: 页面里没有可靠的年代依据, cid 前缀 (`48midv`) 与合法的 `1stars` / `h_1275ncac` 同形, 不可作判据. 站点 404 不一定表示 DMM 无此片 (2026-12-15 实测 12 个样本: 8 个有页面 (RCTD-072 / NCAC-116 / YLWN-247 / SSIS-001 / STARS-100 / SOE-001 (2008) / SDDE-733 都是正确的片, MIDV-023 是上面的同号旧片), ABP-123 / IPDT-001 / PGD-001 / MIDE-001 站内没有). 连通性探测打 `/movies/` 列表页 (不打首页, 首页可由 Cloudflare 缓存应答而反映不出作品页). 默认直连 (`use_proxy=False`), 每 5 秒一次, 与演员来源共用 `host_gate` 主机门 (`www.javdatabase.com`, 最小间隔 5 秒).
- **`avwiki_perfect`** (`sites/avwiki_perfect.py`, AV女優パーフェクトWiki = `https://seesaawiki.jp/av_video/`; 与演员来源 `avwiki_perfect` 是同一 `SiteName` 的双料站, **不是 `avwiki` (av-wiki.net)**; 影片类追加在默认有码兜底路由 javdatabase 之后, 并新建**素人 (`ContentType.AMATEUR`) 默认兜底链, 只放它**): 只补 `actors` (`rescue_fields = {ACTORS}`, 同 avbase; 标题 / 配信日也一并产出, 但只作为身份核对的维度, 不用来补空字段). 这个 wiki 的用途是「查素人系作品里没署名的女优」: MGS 素人厂牌 (シロウトTV / ナンパTV / ラグジュTV / ARA / ドキュメンTV / プレステージプレミアム / Jackson / ION / S-CUTE / 五十路ん / 最強属性) 各有一页 `/av_video/d/<厂牌名>` (页名按 EUC-JP 编码, 与 sougouwiki 共用 `crawlers/seesaawiki.py`), 页内一张 `IMG/ID | TITLE/ACTRESS/DATE` 表, 每行第一格是品番 (MGS 全码, 如 `261ARA-587` / `SIRO-5728`), 第二格是标题、`AV女優名：…`、メーカー / シリーズ、`配信日：YYYY/MM/DD`. **不使用站内检索 (与原任务设想不同)**: 站内检索是 `GET /av_video/search?keywords=…` (页上表单), 但该主机 robots.txt 写着 `Disallow: /*search?` (同时禁 `/*/l/` 页面一览、`/wiki/`、`/*/e/` 等), sougouwiki 同样因此只取 `/d/` 页; 本来源遵守 robots, 没有向检索地址发过任何请求 (因此没有检索结果页的夹具). 代价: 只能走「品番前缀 → 厂牌页」对应表 (`LABEL_PAGES`, 页名与前缀取自 2026-12-15 实测页面; 表里没有的前缀 `accepts` 为假、不发请求), 且**只覆盖页上列出的作品**. `accepts`: 内容类型为空 / 有码 / 素人, 且番号前缀 (`prefix_digits`, 不计开头数字段与短横线) 在表里. 每部最多 2 次请求 (厂牌页, 其次系列页 (GANA 的「マジ軟派、初撮。」、ARA 的「募集ちゃん〜」), 两页范围不同), 进程内缓存已解析页面 1 小时 (`clear_cache()`), 经 seesaawiki.jp 主机门 (与 sougouwiki 两个来源 + 本来源的演员页合计最小间隔 3 秒). 默认直连 (`use_proxy=False`), 约每 5 秒一次. **命中**: 页面品番与查询番号 `select_number_index` 相等 (精确优先; 只差开头数字段 (`ARA-423` 对 `261ARA-423`) 且唯一才取; 两侧数字段都写了且不同 = 不同作品, 无短横线写法 `SIRO5728` 等价), 不回退首条; 厂牌页没有 / 该行没有确定演员时再看系列页, 都没有返回 `None` (没有「站点明说没有」的 `NOT_FOUND`, 因为页面只是不全); 404 / 解析不出同样返回 `None`, 取不到答复 (超时 / 5xx / 拦截) 才冒泡. **演员的确定性** (真实页面证据, 2026-12-15 对已取的 20 多个页面 (厂牌页 / 系列页 / 演员页) 共约 11500 行作品行的统计): 编辑者对没把握的名字套灰字黄底的 `<span style="color:gray;background-color:yellow">`, 后面带站点的「页面不存在」标记 `<small><a …/e/add?…>?</a></small>` (显示为「八神七々実?」, 共 290 处, 无一例外同时有黄底); 完全不明写黄底的链接「？？？」 (指向页名「？？？」, 约 2700 处; 如 SIRO 页 400 行里 44 行、KANBi 页 388/400 行). 确定的名字是指向她自己页面的普通链接. 规则 (`actor/sites/avwiki_perfect.parse_works`): 只有不在黄底里的链接、且名字不以半 / 全角问号收尾才产出; 黄底内一律不确定 (不产出); 没有链接的裸文字 (多是编辑者写坏的 `[[…` 标记, 实测 1 行) 不当名字; 名字**中间**的 `?` (页名「都?あやめ」) 是站点对编不出异体字的替换, 不算不确定. 同一行有确定也有不确定的名字时只留确定的 (演员页里的多人作品行实测存在); 整行都不确定就当没有演员, 返回 `None`. 多人作品页面顺序即出演顺序. **已知限制 (实测)**: 厂牌页只列约 400~500 部最近的作品: SIRO 5252~5728 (总到 5728, 覆盖约 7%)、GANA 409~3476 (厂牌页 + 系列页合计 603 部, 稀疏)、LUXU 1375~1897 (到 1897)、ARA 52~587 (厂牌页 + 系列页 500 部)、MIUM 962~1445; 小厂牌几乎全收: DCV 282/297、JAC + JNT、ION. 页内约 7%~11% 的行演员不明 (SIRO 44/400, GANA 厂牌页 27/400), 有些厂牌几乎全不明 (KANBi 388/400, S-CUTE Premire 44/44, 没收进对应表). **有码下架片 (RCTD-072 / NCAC-116 / YLWN-247) 与常见在售有码 (SSIS-001 / MIDV-023) 不在对应表, 不发请求**: 该 wiki 的有码作品只出现在演员页 (按女优名查, 需要先知道演员) 里, 没有按品番的入口; 若用户同意使用站内检索 (需要接受违反 robots) 才能覆盖, 目前不做. 「标题 / 配信日」写进结果只为引擎的兜底身份核对 (至少两个维度一致且无冲突, 否则丢弃) 多提供维度: 标题是 MGS 原题 (厂牌页的行带系列与期号后缀, 如「… 【初撮り】ネットでAV応募→AV体験撮影 2607」), 配信日同时写 `release` 与 `release_digital`.

## 评估过未接入的来源

- **Archive.today**: 不接. 2026-12-10 直连 (家宽出口)、普通 HTTP 请求, 第一个请求 `archive.ph/timemap/<DMM 网址>` 就 302 到 archive.li, 返回 Google reCAPTCHA 安全检查页; 总共只发了 2 个请求 (间隔 8 秒), 第一个就弹, 不是速率引起. 根因: 站点对非浏览器的自动访问一律出 reCAPTCHA (不是 Cloudflare 的 JS 挑战, trawl 这类过盾服务也解不了). 没试且不试: 换出口、换镜像 (archive.is / .md)、浏览器后端 -- 这些都是为了让人机验证放行, 属于绕过验证码, 不做. 需要时只能由用户自己在浏览器里查. Wayback 已覆盖同类需求.
- **SHIROUTO-DB**: 不接. 2026-12-10 查 9 个候选域名 (shirouto-db / shiroutodb x .com / .net / .jp / .info), 只有 shiroutodb.com 能解析, 直连取首页是 2026-05-18 新装的空白 WordPress (只有「Hello world!」示例文章), 没有任何作品数据; 网页搜索两次 (标准 / 扩展) 都没找到叫这个名字的资料站. Wayback CDX: shirouto-db.com 只有 5 条记录, 2024-04 起全是 302 跳到域名停放页, 没有作品页存档; shiroutodb.com 无记录. 没试: 其它拼法、请用户给网址.

## 连通性探测

`Crawler.check_connectivity` / `ActorCrawler.check_connectivity` 是「网络检测」页的逐来源探测点, 缺省 GET `base_url` 并带上已合并的 cookies 与 headers, 与刮削同用一条 HTTP 通道 (代理 / 指纹 / 限速 / 同源 Referer), 判定复用 `net/errors.py` 的拦截分类. **入口不是 `base_url`、或失效域名仍回 200 跳转壳的来源必须覆盖它**: 前者否则误报不可达 (入口 404 / 是 API 端点), 后者否则误报可达; 缺凭据的来源返回 `SKIPPED` 并给出 `SkipReason`. 探测是单次尝试 (重试只会把同一个结论拖长), 编排与端点见 [api.md](api.md) 的 `/network/check`.

**详情页截取**: `crawlers/http.py::capture_detail` 在详情阶段按 ContextVar 记下文本类应答 (不含请求头与 Cookie), `Crawler.fetch` 包住 `_scrape`, 搜索阶段不进详情页; 调用方用 `collect_details` 在 `fetch` 外取页面, 它的 `search` 收搜索阶段的请求 (`capture_detail` 之外, 至多 `MAX_SEARCH_PAGES` 份). 引擎只在 outcome 为 `miss` 时把它们并进 `fetch_attempts` 的页面 (经 `page_fetches.attempt_id` 关联), 命中不存; 据此分清「已下架」与「搜索串错了」. 重写 `fetch` 的爬虫必须自己调 `capture_detail` (`tests/crawlers/test_page_capture.py` 合同测试). 页面存入 `sources/pages.py::RawPageStore`.

**站点 Cookie**: `site_config.<站>.cookie` 经 `HttpClient.for_source` 并入该站所有请求 (直连、渲染、solver 请求体与复用 clearance 的直连同一份合并结果, 只发往站点域名). `cookie_expires` (隐藏字段, 键随 `cookie` 裁剪; 某项的值被改而补丁没带新的过期时间时, `config/manager.py::_drop_stale_cookie_expires` 同步删掉该项记录) 记导入时的过期时间, `HttpClient._merge_cookies` 每次发请求前剔除已过期项, 来源实例自己的副本 (`Crawler.cookies`) 同样处理; 不靠设置重建. 导入解析在 `net/cookie_import.py` (纯函数, 不含值的错误与跳过报告; cookie 的 domain 须是站点主机或不短于注册域的父域, 公共后缀不收; 同名重复时更具体的域生效, 被覆盖的那份报 `overridden`), 接口在 `api/routes/site_cookies.py`, 写入走 `config.py::save_config_patch`. 站点在 `CrawlerProfile.login_probe` 声明探测页与已登录 / 未登录标记, 「测试登录」与刮削中的未登录警告 (`HttpClient._note_login_state`) 共用 `crawlers/login_probe.py`; 标记依据公开页面结构, 未经真实账号验证, 改标记须有新证据.

## 番号入参

`SearchQuery.number` 就是 `ScrapePayload.number`; Handler 不解析番号. 来源路径不同则字符串形态不同, 爬虫不能假设「一定已经带短横线、一定是大写」:

| 来源路径 | 番号来源 | 是否重写 |
|------|------------|------------|
| 库扫描 / 按 `media_id` 刮削 | `parse_file_info(path).number` | **会.** 路径解析命中已知形态时改写成目录号 (插入 `-`、拆分前导零、FC2/HEYZO 族规则、字母大写、剥 CD / 字幕尾标). 规则只在 `parsing/file_info.py`, 本文不列出规则表 |
| 用户任务只填 `number` | submission 字符串 | **不会.** 原样写入 payload; 空 `content_type` 只调用 `infer_content_type`. |
| 按 `media_id` 同时填写 `number` | submission 字符串 | **不会.** 空白 `number` 视为未填写, 回退到只按路径解析. |
| RSS 自动入队 | `extract_number` | **会** (与路径同一套已知形态); 未命中则没有番号, **不会**把标题原文当番号. 源上设置了 `number_pattern` 时只采用该正则, 见 [feeds.md](feeds.md) |

落库 `Metadata.number` 也是这份 payload 原样 (UNIQUE 忽略大小写, 保留首次写入的大小写), 因此补刮 / RESCRAPE 可能再次把无横线手填号送入爬虫.

## 检索命中

站点检索是模糊匹配, 与「哪条结果算命中」有关的比对都由爬虫自行处理:

- 番号: 站内 ID 带 `-` 时, 入参 `HEYZO-3607` 与 `HEYZO3607` 都应能对上 (大小写, 短横线与空格不参与比对). 两侧都带短横线时位置须一致, 折叠后同串不算命中. 不允许把 `_` 改写为 `-`, 除非该站把两种当成同一部. 欧美日期号 (`Studio.YY.MM.DD`) 的年份 2 位与 4 位写法, 以及 FC2 的 `FC2-PPV-<id>` 与 `FC2-<id>` (官方电子市场只写带 `PPV` 的写法, 索引站多写不带的写法), 都视为同一番号. 比对与归一用 `crawlers/parsing.py` 的 `fold_number` / `is_same_number` / `fc2_article_id` / `leading_token`.
- 检索形态: 站内写法省略番号开头的数字段时比对放宽到「仅差数字段」, 由 `select_number_index` 取条目 (精确优先, 仅差数字段者唯一时才取). 检索词与 URL 随形态而变的来源按 `crawlers/parsing.py::number_variants` 逐个形态尝试, 命中即止; 候选只由 FC2 的两种写法, 站点省略的数字段与素人系标签 (`parsing/file_info.py::SUREN_LABELS`) 三处产生. 已知站内只写某一种写法的来源把该写法排在首位 (如 airav 的 `FC2-PPV-<id>`), 少发一次请求.
- 演员: 检索行或实体的名字 (含别名) 与查找名相等才算命中, 用 `normalize_name` / `fold_name` / `is_same_name`; 站内的注记括号, 拆名规则由各站自行剥离.
- cid 与检索串: 由番号推 DMM / r18dev 的 cid 一律用 `crawlers/work_number.py::split_cid_number` 拆前缀与数字 (分隔符前的整段是前缀, 数字也算, 开头的纯数字门店码丢掉), 不要各写正则; 单用 `[a-z]+` 会把带数字的前缀截断.
- 确认不了的结果视为该来源无此番号 / 无此演员, 不允许回退首条. 检索列表命中不构成确认: 重定向对爬虫不可见, 站点可能把入参转到相近番号的另一部, 因此跳转后的详情页须再按页面自报的番号 (`canonical`) 确认一次. 站点特例见 [content-routes.md](content-routes.md).
- 未命中的记法: 站点明确回答「没有这个番号」(404 / 空结果) 是未命中, 返回 `None`; 只有取不到答复 (超时 / 5xx / 拦截页) 才是来源失败并冒泡 `SourceError`. 多候选逐个尝试时, 全部候选「不存在」不构成失败, 不得把最后一个 `RequestError` 当作来源结果抛出.
- 站点私有形态: 站内番号特有的前后缀只在来源内剥离, 不进入 `parsing.py` 的跨来源判等与 `number_variants`; 还原成番号后再交给 `number_match` / `select_number_index` 核对. 同一来源的检索与详情共用同一套还原与取舍规则, 否则详情产出的 `number` 与检索用的键会分叉.

## 来源自建索引

站点本身提供全量目录时, 来源可以在实例内缓存一份索引, 用它替代逐个候选探测:

- **回退顺序**: 索引命中 → 直连候选 → 检索接口兜底. 索引未就绪 (首次拉取中 / 拉取失败退避中) 时直接落到后两档, 索引不可用不允许让整个来源失效.
- **缓存位置**: 挂在该来源的爬虫实例上. 工厂热重载会重建实例, 索引随之丢弃并重新拉取; 索引只服务这一个来源, 放进程级会与热重载和配置切换脱节.
- **刷新**: 到期重新拉取; 失败时保留旧索引并退避, 不清空. 首次拉取失败同样退避, 否则每个刮削请求各付一次超时.
- **解析**: 大正文的解析与建模搬到 `asyncio.to_thread`, 不让它阻塞事件循环; 内存里只保留检索要用的字段, 正文用完即释放.
- **连通性探测不取索引**: 索引正文按 MB 计, 探测与逐站点重试都付不起, 探测仍落在与索引同 host 的轻量端点上.

## HTTP 层

`WebClient` (`net/http.py`) 是唯一出站 HTTP 通道: 失败抛出 `RequestError` (`SourceError` 子类, `failure` 位于异常上), `ok_statuses` (如 RSS 304) 仍算成功. `HttpClient` (`crawlers/http.py`) 是其薄封装; 启用浏览器渲染的来源由 `for_source` 派生视图改用浏览器, 爬虫与插件均经由它.

- **站点 cookie 由视图携带**: `for_source` 派生的视图以 `SiteConfig.cookie` 为默认 cookie, 视图上所有带 cookie 的入口 (`get_*` / `post_*` / `request` / `check` / 浏览器渲染) 在调用方未给时用默认值, 给了时按键合并, 调用方同名键优先. 默认 cookie 只发给站点域名 (入口地址与 `base_url` 的注册域) 及其子域, 图片 CDN 等其它主机不附加, 调用方显式传入的 cookie 不受限; `for_source` 的 `urls` 由工厂传入来源 profile 的入口地址. 爬虫不必也不应逐处传 `cookies=`; 新来源只要经 `for_source` 取得 `client` 即生效. 直接取 `web_client` 发请求会绕过默认值, 须自行带 `self.cookies`. profile 自带的 cookie / headers 仍由爬虫自行传入. `tests/crawlers/test_site_cookie.py` 遍历两个注册表断言每个出站请求都带配置的 cookie.

- HTML 页用 `get_html`: `get_text` + `classify_block`, 命中拦截 / 空页抛出 `SourceError`.
- JSON API 用 `get_json` / `post_json`, 不执行 HTML 启发式; `post_json` 载荷可以是 object 或 array (Yii 式 RPC).
- `download` / `ResourceStore.acquire` 失败即跳过, 不阻断调用方: 调用方 `except RequestError: return None` / 返回 `bool`, 不经由第二套错误通道. `ResourceStore.acquire` 另按重定向终址拒收上游改派的占位图 (DMM 的 `now_printing`), 由多 URL 试探回退.
- `WebClient.download` 一律单连接流式: 整段一次 GET (限速器计一次), 边收边写同目录临时文件, 校验长度后原子改名, 失败不动 `dest`. 重定向终址取自这次 GET 的应答头 (`reject_final_url`), 不发 HEAD 探测. curl 读流异常 (`CurlError`, 同时是 `OSError` 子类, 须先于写盘 `OSError` 判定) 视为断流, 带 `If-Range` 用 `Range` 从已写处续传 (退避 1-2 秒, 次数有限); 上游忽略 `Range` (回 200)、应答带 `Content-Encoding`、续传总长与首次不符时不拼接: 前两者从头重下, 后者失败. 预告片与 r18 数据包传 `max_bytes` 上限.
- 多 URL 试探可在子类 `except RequestError: continue`; 全部失败时抛出最后一次异常, 不允许静默忽略为裸 `None`.
- 防盗链: 声明 `CrawlerProfile.same_origin_referer` 的站点, 其 host 由 `build_network_stack` 交给 `WebClient`, 调用方未给 `Referer` 时补 `https://{host}/`; 站点按前缀匹配, 结尾斜杠不可省略.

### 拦截判定

模式表在 `net/errors.py::classify_block` (正文启发式优先, 失败响应正文次之, HTTP 状态兜底). `get_html` 是 HTML 站的入口, 表单 POST 用 `post_html`: 该路径只直连 (浏览器渲染只提供 GET), 拦截判定与 `get_html` 相同; 爬虫不得自行判定拦截、不得 import Recorder — 来源 outcome 只在 `invoke_source` 写入, 见 [observability.md](observability.md).

## 限速

`RateLimiters` (`net/http.py`) 为每个 host 维护独立的平滑漏桶, 优先级 (高 → 低): `network.rate_limits[host]` → `scraping.site_config[site].rate_limit` → `network.default_rate_limit`. host 是更精确的颗粒度 (多个站点可能共享同一 host), 因此 host 优先级高于 site. 实现是容量 1 的严格平滑桶, 不允许突发 — 突发会触发反爬检测.

`rate_limit` 是**频率** (req/s), 不是间隔: `0.2` 即每 5 秒开始一个请求 (`AsyncLimiter(1, 1/rate)`). 它只管相邻请求**开始**的间隔; 站点设置 `max_concurrency` (默认空 = 不限, 即现状) 另管同一 host **同时在途**的请求个数 (`RateLimiters.slot`, 一个按 host 的信号量, 同 `rate_limit` 一样由站点 `base_url` 与来源 profile 的 host 决定, 占用到应答头回来为止; 流式下载的正文不占). **javdb** 的站点默认是 `rate_limit=0.2`、`max_concurrency=1` (2026-12 成批重刮以每 2 秒一次、并发不限连打约 190 次后, 站点把整站判为未登录). 迁移约定: **旧文件缺键** 的 javdb 条目补成站点默认 (`config/manager.py::_SITE_DEFAULTS_FILL_MISSING`); 其它站点的已有设置不动. 保存时这些站点按**站点默认值**判断是否省略 (`_apply_site_default_omission`): 等于站点默认才省略, 所以 javdb 明确填 `rate_limit=2.0` 会明写进 toml、重载后仍是 2.0. 「不限」的写法: `max_concurrency=0` = 明确不限 (留空 = 站点默认, javdb 为 1, 其它站不限); `rate_limit` 没有「不限」, 最大 100 (每秒 100 次); `rate_limit` 留空 (None) 只表示用全局默认限速. javdb 里显式写的 None 与缺键同义 (TOML 存不了 None), 按站点默认. 会话 cookie 回写 (`make_cookie_persister`) 整条目带回, 是否把限速 / 并发值写进 toml 同样由上述规则决定.

## 站点会话: Set-Cookie 回写与登录失效熔断

代码: `net/site_session.py`. 配了 cookie (`SiteConfig.cookie`) 的站点各有一个 `SiteSession`, 保存「当前有效」的 cookie, `HttpClient._merge_cookies` 用它而不是设置里的旧值 (来源实例构造时拷贝的旧值也会被换成当前值).

- **回写**: `WebClient._send` 在每次尝试发出前领一个单调序号, 应答回来后把 `Set-Cookie` (含重定向途中各跳) 交给 `SessionStore.observe`. 只更新请求主机落在该站点注册域内、且设置里配过 cookie 的站点 (按站隔离, `Domain=` 指向站外的忽略); 同名 cookie 只接受序号更大的更新, 先发出的请求晚到不会反向覆盖; `Max-Age<=0` / 已过期的 `Expires` 是删除, 留墓碑防止被更旧的下发复活. `Set-Cookie` 逐跳按各自那一跳的主机归属 (重定向跨注册域时各归各的站); 写回设置前先核对设置里该站的 cookie 仍等于会话上次对齐的内容 (不等 = 用户刚改过, 放弃写回交给 `sync`), 写完以设置里实际存的值为准更新对齐基线; 请求在占到并发名额、真正发出前才合并当时的会话 cookie (`CookieSource` 可调用), 限速许可在占到名额之后再取 (重试与指纹轮换重发前也重新取); 浏览器渲染同样占站点并发名额 (`HttpClient._render`). `Max-Age` / `Expires` 换算成 `cookie_expires` 里的 unix 秒, 会话 cookie 去掉过期记录.
- **持久化**: 更新后的值经 `app.runtime.make_cookie_persister` 走 `ConfigManager.update` 写回 `SiteConfig.cookie` / `cookie_expires` (同设置保存, 值仍是密钥字段, 接口返回时遮蔽, 日志只记名字; 不触发网络栈重建). 去抖: 值与设置里已有的相同不写; 同一站点两次写盘至少隔 60 秒 (`DEFAULT_PERSIST_INTERVAL`), 间隔内的变更挂起、到点合并写一次; 进程退出时 `flush`. 会话仓库跨热重载保留; 重建时 `sync` 发现设置里的 cookie 与上次对齐的不同 (用户重新导入 / 手改) 才以设置为准重置, 否则保留内存里更新的值.
- **熔断**: 只有 probe **显式声明**了登录 cookie 名 (`LoginProbe.login_cookie_names`, javdb 只声明 `remember_me_token`: 只为过 over18 导入了 `_jdb_session` 的匿名用户不纳入熔断, 他们在无码条目上也会遇到整页登录表单, 那不代表登录失效) 且设置里配了其中之一的站才受管; 没声明的站 (如 javlibrary, 不需要登录) 一律不熔断, 配了 timezone / `_ga` / `cf_clearance` 之类的杂项 cookie 也一样. 声明经 `SessionStore.sync(..., login_names)` 由 profile 汇总, 不依赖爬虫实例有没有建出来. 信号分强弱: `SourceError(LOGIN_REQUIRED)` (`reject_login_page`, 整页登录表单) 是**强信号**, 一次就熔断; `_note_login_state` 的正文子串判定 (`LOGGED_OUT`) 是**弱信号**: 本进程里先见过该站 `LOGGED_IN` 之后, **只要再出现一次** `LOGGED_OUT` 就熔断 (限流页、临时登录页也算, 这是有意的取舍: 宁可停下来让人看一眼); 没见过「已登录」时要连续 3 次 (`WEAK_LIMIT`), 「已登录」页面清零计数. 序号: `WebClient` 在占到并发名额、取完限速许可、合并 cookie 之后才给请求领序号 (`site_session.last_send_seq`), 登录信号带的是真正发出的那次请求的序号; 会话重置 (用户导入 cookie) 同时给 cookie 更新和登录信号设下限 `floor` / `login_floor`, 此前发出的请求晚到既不能覆盖新 cookie 也不能重新触发熔断; 手动解除 (`release_login`) 只给登录信号设下限, 不给 cookie 更新设. 重置时 `stale` 不清空 (值变了的名字把旧值并进去), 旧 worker 里的爬虫实例构造时拷贝的 `Crawler.cookies` 旧值请求时仍被过滤. 触发后会话进入 `login_lost`. 之后 `Crawler.fetch` / `ActorCrawler.fetch` 在发请求前直接抛 `SourceError(LOGIN_REQUIRED, detail="circuit_open")`, 不发任何请求; 没配登录 cookie 的站点不受影响. 熔断跳过按「没发请求」处理: 不记失败、不写 `tried_at`、不改库里已有快照与 `_stale` 的原因和时间 (`frozen_sites`; 本次身份核对得到的 `_identity` / `_rescue` 照常叠加, 影片字段、库里标记、第二层结论口径一致), 库里已有的快照照常参与聚合 (非缓存重刮也是: `frozen_snapshots` 把库里的 raw 单独交给聚合, 不依赖 `use_cache`); 任务摘要里只留一条 `login_required` / `circuit_open` 的 outcome (不再另记缓存命中). 第二层逐站结论记 `skipped` (`basis=circuit_open`, 没有快照的站也留一行), 补抓清单据此单列 `circuit_skipped`. 解除: 该站 cookie 设置被更新 (设置保存引起重建时 `sync` 发现值变了就重置会话)、导入 cookie 接口 / 「测试登录」确认已登录 (`SessionStore.release_login`, 导入的值与原值完全相同时也解除), 或 `POST /api/config/sites/{site}/login-circuit/retry` (`GET .../login-circuit` 查状态); 重试后再撞登录墙会重新熔断. 注意 javdb 按 IP 限次时搜索页同样渲染登录面板 (强信号), 也会触发熔断.
- **界面**: 进程内告警栏 `app/alerts.py::AlertBoard`, `GET /api/system/alerts` 返回条目 (`code` / `severity` / `params`), 变化时广播一条 `log` 事件 (`data.type == "system.alerts"`); 前端 `SystemAlertsBanner` 在每页顶部显示 (熔断带「重试」与「打开设置」). 告警另有 `scan_only_duplicates` (只扫描的库里同番号, 见 [data-model.md](data-model.md) 重复影片检查), 站点相关两类: `site_login_lost` (`params.site`) 与 `missing_dependency` (见下).

### 账号停用、请求预算、拟人节奏与按需抓取

背景: 2026-12-12 javdb 页面写「帳號已被臨時停用: 系統檢測到該帳號的瀏覽速度遠超正常用戶 ... 將於 2026-12-13 12:02 (UTC+08:00) 自動恢復」(03:55 起 7 分钟约 190 次请求); 登录 cookie 没坏, 停用到期前重新导入也没用.

- **停用识别** (`crawlers/login_probe.py`): probe 声明 `suspended_markers` (默认 `SUSPENDED_MARKERS`, 不区分大小写: 繁体「帳號已被臨時停用」、简体「账号已被临时停用」, 英文 `account has been temporarily suspended` 等) 与恢复时间正则 `suspended_until_pattern` (`YYYY-MM-DD HH:MM[:SS] (UTC+08:00)`, 时区从括号里取; 没写恢复时间按 24 小时 `DEFAULT_SUSPEND_SECONDS`). 英文与简体措辞、javlibrary 的停用页措辞是推断的, 没有用真实页面验证. 判定收窄 (第 4 批评审 M1 / M-3): 判之前先去掉站点声明的用户内容容器 (`LoginProbe.user_content_selectors`, CSS 精确选择器: javdb `.review-items` / `#reviews` / `.comment-list`, javlibrary `#video_comments` / `#video_reviews` / `.comment`; 没声明的站不剥任何容器, 不按 class 子串匹配, 免得 intro / description / preview 一类布局 class 把停用页剥掉), 评论里出现停用字样不算. 这些选择器是按公开页面结构推断的, 没有对着真实页面核对: 12-12 那次的原始页没有留下 (当时开发版还没有原始页面库). 探测第一次撞到停用页时, 原始页要留存下来 (详情阶段的页面已随 `fetch_attempts` 进 raw-pages; 搜索阶段的没有, 列为后续项), 以后补成夹具再核对这些选择器; 页面其它位置 (独立停用页、带搜索结果卡片的普通页顶部 flash 区) 的停用提示照样判停用, 不因页面有正常内容豁免; 恢复时间只在命中标记之后 400 字符内找 (没有全页兜底); 英文标记 (推断的) 必须附近解析出恢复时间才算, 中文标记缺时间照样算 (按 24 小时). 记下的恢复时间 `site_session.resolve_suspend_until`: 最多现在 + 7 天, 解析出的时间已过去 (时区偏差) 改成 1 小时后探测. 检查在 `HttpClient.get_html` 里, 先于 `_note_login_state` 与爬虫的 `reject_login_page` (停用页同样带登录面板, 不能被当成登录失效). 命中即抛 `SourceError(ACCOUNT_SUSPENDED, detail="suspended")` 并 `SessionStore.suspend` 记 `suspended_until`; 告警栏 `site_account_suspended` (`params.until` 为 unix 秒, 前端按本地时区显示「账号停用到 <时间>, 届时自动恢复, 期间重新导入 Cookie 无效」, 不给「重试」).
- **熔断与状态存放**: 停用状态 (`suspended_until` / `suspended_at` / `hits`) 与请求预算计数一起存数据目录 `site_state.json` (`site_session.STATE_FILE`, 整份临时文件加 `Path.replace` 原子写, 跨重启保留; 不放 config.toml, 因为不是用户设置). 到期前 `Crawler.fetch` / `ActorCrawler.fetch` 经 `guard_site_access` 直接抛 `SourceError(ACCOUNT_SUSPENDED, detail="account_suspended")`, 不发请求, 按冻结口径处理 (同登录熔断: 不写 `_stale`、不记失败, lineage 记 `skipped` / `basis=account_suspended`, 补抓清单 `circuit_skipped` 也包含它). 导入 cookie、测试登录 (停用中不发请求, 返回 `reason=suspended` 与 `suspended_until`)、`release_login`、会话重置都不解除停用; 手动重试接口停用中返回 409 (只在到期前; 到期后不再 409, 由探测请求决定), `force=true` 才清停用. 到期后只放一个探测请求 (`probing_since`, `PROBE_TIMEOUT=300` 秒, 其余请求继续被跳过): 只有到期后的探测请求 (`site_session.probe_active`) 取回干净页面才 `confirm_probe` 解除停用, 停用期间或到期后的非探测请求即便拿到正常页面也不解除; 又遇停用页按新时间重新熔断; 探测没有结论 (网络错误等) 则 `end_probe` 后由下一个请求再探.
- **逐请求闸门** (`net/http.py::WebClient._gate_request`): 请求占到并发名额、取到限速许可之后、`record_request` 之前再查一次停用与预算 (`SessionStore.request_gate`); 不放行就按「没发请求」抛 `SourceError` (停用 `ACCOUNT_SUSPENDED`, 预算 `RATE_LIMITED` + `budget_exhausted`), 不记请求、不当失败. 所以停用识别之后还在排队的请求不会发出. 等名额与限速许可的时间记入 `queue_clock`, 不计入第三段取回时限 `RESCUE_TIMEOUT`.
- **请求预算** (`SiteConfig.hourly_limit` / `daily_limit`, 空或 0 = 不限; javdb / javlibrary 的空 = 站点默认): 按站计数, 滚动窗口 (1 小时 / 24 小时), `WebClient.request` 取到限速许可后、真正发出请求时记一笔 (浏览器渲染 `acquire` 同样), 只对配了上限的站记数, 图床等非站点域名不计; 计数存 `site_state.json`, 重启后保留. 超限的站这次刮削直接跳过: `SourceError(RATE_LIMITED, detail="budget_exhausted")`, 冻结口径, 不熔断, lineage `basis=budget_exhausted`, 补抓清单同样列为 `circuit_skipped`.
- **拟人节奏**: `SiteConfig.jitter_seconds` (0 到 600): 间隔 = `1/rate_limit` + 0 到 `jitter_seconds` 均匀随机 (`net/http.py::SpacedLimiter`, 随机源可注入). javdb 默认 `rate_limit=0.1` (基础 10 秒) + `jitter_seconds=20` (实际 10 到 30 秒), `max_concurrency=1`, 每小时 240、每天 2400; javlibrary 默认 `rate_limit=0.1` + `jitter_seconds=10`, 并发 1, 每小时 200、每天 2000. 这些默认由 `_SITE_DEFAULTS_FILL_MISSING` 只在旧文件缺键时补, 规则同 `rate_limit` / `max_concurrency`; `rate_limit` 下限已从 0.1 放宽到 0.01.
- **按需抓取** (`SiteConfig.on_demand`, javdb / javlibrary 默认开): 开启后该站留在主路由 / 字段链的原位置, 但前两段只用库里的旧快照 (cache-only, 不发请求, 有旧快照就照常参与字段聚合, 标签、系列等字段不丢; 缓存模式与非缓存模式一致), 第三段才按触发条件决定要不要请求新数据 (`handlers/scrape.py`, `engine._fetch_one(on_demand=, live=)`; `content_routes` 不改, 关掉即恢复每部都抓; `only_sites` / `fresh_sites` 点名的站不按需). 主路由里除按需站外一个来源都建不出来时, 按需站退回成每部都请求并登记告警 `on_demand_fallback` (`handlers/scrape.set_alert_sink`, 下一次主路由正常的刮削清掉). 任务摘要 `on_demand_triggers` 记按需站这次的触发原因 / 未触发. 触发后取回的新数据按「来源是这个站的字段整体重取」处理 (`engine._reassemble_on_demand`): 通过身份核对则用新数据替换 `state.fetched[key]` 并重组这些字段 (值、`field_sources`、`raw` 三者一致); 被 DISCARDED 则排除这个站再重组 (旧快照给的字段不再署它的名); 请求失败 / 超时则旧快照继续参与, 记入 `stale_fallback` (库里保留并打失败标记; 新结果与线索对不上时不沿用旧快照); 第三段遇到熔断 / 停用 / 预算 / 闸门跳过 (`SKIP_DETAILS`) 记 SKIPPED, 不算请求过 (不进 `rescue_sources`、没有触发原因、不做身份核对). 按需站的旧快照被 `retry_decision` 判为 refetch (带 `_identity` 的 held / disputed / demoted, 或 `_stale` 的固定原因) 时它没进聚合, 单独触发一次复查 (触发原因 `stale_snapshot`, 计入 `on_demand_triggers`); 没有标记的按需站不会因此触发. 没发请求的站 (冻结的、`skip_reasons` 里的: 按需站没触发 / 熔断 / 停用 / 预算 / 闸门) 并入 `_unverified_sites`, 它在身份待审里的差异行沿用上次, 不被当成「核对过」清掉. 按需站是主来源, 快照不打 `_rescue` 标记 (照常当证据用: 还原和谐字词、标签证据、和旧 NFO 比对), 只有真正的兜底来源才打, 复用兜底来源机制 (`aggregate/rescue.py`, `engine._guarded_rescue`: 触发条件、身份互证、只补空字段). 触发条件 = 兜底的触发条件 (权威来源本次没结果含被身份核对排除, 或简介 / 竖版封面 / 缩略图 / 剧照 / 非男优演员任一为空; 共演缺口不触发按需站) 加 `identity_unsettled` (本次站级身份核对有 disputed / held, 需第三方佐证). 评分单独不触发. 取回的结果仍走身份互证; 只因身份存疑请求时没有字段可补, 结果仅供核对与佐证, 不会自动解决 held / disputed. `rescue_fields` 按各站 `_scrape` 实际能解析的字段声明 (javdb: 标题 / 演员 / 导演 / 标签 / 系列 / 发售日 / 时长 / 发行商 / 制作商 / 缩略图 / 剧照 / 预告; javlibrary: 去掉系列 / 剧照 / 预告). 没触发的按需站: 库里原快照不变、不打 `_stale`, 加入 `frozen_sites`, `skip_reasons[site]=on_demand_not_triggered`, lineage `skipped` / `basis=on_demand_not_triggered` (不算补抓缺口); 旧快照的评分照常并入综合评分, 取回的按需候选通过身份核对后其评分与人数 (`score_count`) 也并入 scores (第三段站的评分原本不并入, 这里专为按需站新增, 所以按需与否综合评分口径一致). 任务结果的 `rescue_report` 每站带 `triggers` (为什么请求) 或 `reason=on_demand_not_triggered` (为什么没请求).
- **已知详情地址**: `Crawler.reuse_known_url` (javdb 开, javlibrary 未开): 库里已有该站快照且记着 `source_url` (不是被身份核对排除 / 留待审的快照) 时, 引擎经 `FetchOptions.known_url` 交给爬虫, 基类 `_fetch_known` 直接请求详情页 (1 次请求, 地址须在该站 `base_url` 之下, 统一补 `locale=zh`); 点名重刮的站 (`fresh_sites`)、被判为 refetch / skip 的快照 (disputed / demoted / 身份排除) 不用旧地址; 详情页 404、番号对不上、或旧快照有值的关键字段 (`FetchOptions.known_fields`: 标题 / 演员 / 片商) 在新结果里没有时才退回搜索 (旧快照本来就没有的, 如 FC2 / 素人片, 不算缺); 退回搜索时已截下的旧地址详情页丢掉. 状态文件 `site_state.json` 解析失败时先改名为 `site_state.json.bad-<时间>` 留存再从空开始.
- **第一层 fetch_attempts**: 只记真发出去的请求. 熔断 / 账号停用 / 预算用完 / 逐请求闸门拦下 (`SKIP_DETAILS`) 与按需站没触发都不写 (`engine._fetch_one`、`actor_scrape` 的 `_attempt` 处判 `exc.detail`); 详情阶段的 `capture_detail` 跟着 `_scrape` 在 `Crawler._fetch` 里.
- **后续项**: 重组后空字段没有二次兜底 (L-2)、actors 的 `item_sources` 残留 (L-3), 以及搜索阶段的停用页留存到 raw-pages.
- **javlibrary**: 接入停用识别、预算、节奏与按需, 但没有声明 `login_cookie_names` (登录 / 未登录页标记没有用真实账号验证, 误熔断比不熔断代价大), 所以不接登录熔断.

### 启动时检查可选依赖

`net/backends.py::missing_browser_packages`: 设置里用到本地浏览器引擎 (patchright / camoufox) 却 `importlib.util.find_spec` 找不到时 (典型: 在开发环境里跑了不带参数的 `uv sync`, 把 `browser` extra 删了), 启动 (`bootstrap`) 与每次热重建 (`AppRuntime._rebuild`) 打 warning 日志 (写明缺哪个包, 修复 `uv sync --all-extras` 或 `just sync`) 并登记 `missing_dependency` 告警; 不阻止启动. 「用到」: 站点 `use_browser` 不是 `off`, 且全局 `network.browser.backend` 或该站 `browser_backend` 写明了引擎, 或该站一定要过盾 (`use_browser=always`, 或 profile 声明 `needs_browser`, 如 javlibrary) 而走默认顺序. 注意全局首选后端缺包时设置校验本身就会拒绝 (`_require_browser_engine`).

## 代理

`WebClient` 按 host 解析代理: `scraping.site_config[site].proxy` 覆盖全局 `network.proxy`; 站点 `use_proxy=false` 表示该站点的 host 直连, 站点代理与全局代理都不使用. host 取自来源 profile 的 URL 与配置的 `base_url`, 与限速器是同一份集合, 不在其中的 host (CDN 等) 仍走全局代理; 多个站点共享 host 时按注册顺序最后一次写入生效. 代理按请求传入, 会话与 cookie 不随代理拆分; 调用方传 `use_proxy=False` 时强制直连, 站点级配置不参与 (本机 solver 服务用).

浏览器通道: `HttpClient` 的渲染视图把 `SiteConfig.proxy` 逐请求交给 `BrowserPool.get_page(proxy=)`, 浏览器池的重建判据仍只看全局配置.

- patchright / camoufox: 站点代理在该来源 context 创建时设置, 站点代理变化则重建该来源的 context; 未设置时沿用浏览器启动时的全局代理. 凭据按 Playwright 要求与地址分开传 (`net/browser.py::playwright_proxy`). 启动时不需要全局代理 (Playwright 文档的 context 代理示例即无全局代理启动).
- solver: 站点代理写入 `request.get` 请求体与 `sessions.create` 命令 (带会话的请求忽略请求体里的代理), 代理变化则销毁并重建会话; clearance 直连复用同样改用站点代理 (clearance 绑定出口). 未设站点代理时不带 `proxy`, 出口由服务自身配置决定.
- bsk: 驱动用户自己的浏览器, 不接受代理, 只记警告.
- 站点级 `use_proxy=false` 只作用于直连 (`WebClient`), 不改变浏览器后端的出口. 图片等资源下载 (`download`) 的 host 不在站点集合内时用全局代理.

## 浏览器指纹与渲染

`WebClient` 基于 curl_cffi, 指纹按 host 记忆: 该 host 的首次请求取进程默认值 (构造期随机选定并记入日志), 命中 403/406 判定为站点拦下此指纹, 换下一个未试过的指纹重发, 换过的指纹对该 host 保持; 该 host 的指纹全部被拒后不再轮换. 轮换不占 `max_retries` / `max_attempts` 的重试预算, 单次尝试的探测同样会换指纹.

Cloudflare managed challenge 只能执行 JS 越过, 因此受保护的来源由 `HttpClient` 的渲染路径经由浏览器: 后端由 `network.browser.backend` 给出有顺序的列表 (`patchright` / `camoufox` / `bsk` / `solver`, 空则按网站自己的顺序, 再回落到 `net/browser.py::DEFAULT_BACKEND_ORDER` = solver → patchright → camoufox; 旧的单值 `off` / 后端名在加载时迁移为列表), `BrowserPool` 逐个尝试: 后端返回失败或正文仍是 `_FAILOVER_BLOCKS` 中的拦截 (挑战 / 封禁 / 空响应) 就换下一个, 按来源记住上次成功的后端并从它开始; 来源按 `SiteConfig.use_browser` 三档路由 (设置页可编辑): `auto` (默认) 先直连, 首次命中 `classify_block` 的 `cloudflare_challenge` 后该来源改用浏览器并保持 (记在 `BrowserPool.challenged_scopes` 即 `net/challenge.py::ChallengeMemory`: 随池存活、热重建后仍在, 但 12 小时后过期重新直连试一次, 并与来源当时有效 cookie 的签名绑定, cookie 变了记录失效; 记住后渲染因后端不可用 / 取页失败 (非质询没过) 而失败时忘掉记录并直连一次). `CrawlerProfile.needs_browser` 声明的已知被挡来源 (javlibrary) 在 `auto` 下由视图自己的标志一开始就走浏览器, 不写入共享记忆, 不过期; 来源配了有效 cf_clearance 时不预切换, 先直连. 直连层 `WebClient.request(challenge_fails_fast=True)` 只在调用方能转浏览器时 (`HttpClient._get_html` / `check` 在 auto 且 `BrowserPool.has_usable_backend` 为真时) 传入: 质询应答 (`cf-mitigated: challenge` 头, 或 403 / 429 / 503 加质询页正文) 不换指纹不重试, 一次即以 `cloudflare_challenge` 失败并只记 info; `get_json` / `get_bytes` / `download` / `post_html` 与 `off` 模式没有地方可转, 保留指纹轮换与重试, 质询过程日志降为 info, 最终失败仍记 error. solver 复用 clearance 直连时, 导入 cookie 里的同名 `cf_clearance` / `__cf_bm` 不覆盖 solver 得到的; `always` 一律渲染; `off` 一律直连. `SiteConfig.browser_backend` 是该网站自己的有序列表, 仅在全局列表为空时生效 (`BrowserPool.resolve`: 全局非空 → 全局; 否则网站; 否则默认顺序; 旧单值 `off` 迁移为 `use_browser=off`), 只在改用浏览器后生效; 因总有可用顺序, 不再有「无后端」告警. 判定集中在 `crawlers/http.py::RenderPolicy`, `get_html` 与基类 `check_connectivity` 共用; 渲染时本地引擎与 bsk 支持 `wait_for` 等元素可见, solver 不转发; 网络静默只在本地引擎上等 (状态式查询, 上限 3s); `get_text` / `get_json` / `get_bytes` / `download` 仍直连 (浏览器后端只产出渲染后的 HTML, solver 同样不返回正文字节: 二进制下载没有浏览器回退, 被拦时只由指纹轮换处理), 自定义 `check_connectivity` 自选传输. 输出仍按 `net/errors.py::classify_block` 判定拦截, 后端自身的失败以 `RequestFailure.reason` 表达——挑战未解决归为 `cloudflare_challenge`, 不因缺少正文退化成通用错误.

同一来源的连续请求复用同一个浏览器 context (solver 复用同名会话); 引擎惰性启动, camoufox 浏览器二进制在首次启动时下载, 空闲及进程退出 / 热重建时释放. 浏览器池只在 `network.browser` / `proxy` 变化时重建, 其余热重载保留已解决的 clearance; solver 经注入的 `WebClient` 出站, 地址来自 `network.browser.solver_url`, 不允许暴露到公网. FlareSolverr 的会话就是 solver 服务里的一张浏览器标签, 同一会话的并发页面请求会互相覆盖导航, 导致所有调用方读到同一份正文, 且以成功响应返回, 因此同一来源的并发渲染在 `SolverBackend` 里按会话排队. bsk 后端经 `bsk` CLI 驱动用户自装且已连接的浏览器, 要求 0.4.0 及以上: 0.4 起默认开启共享控制, 除空白标签页的首次导航外, 改动页面的命令都要带 `cooperate sync` 返回的一次性上下文. 因此每个请求各开一张标签页, 正文只走只读命令; 写 cookie、点 Turnstile 与关标签页各取一次上下文, 0.4.1 起关页与脚本执行还必须带这次同步的观察 ID. 取完即关: 观察在往返途中失效时重取一次再关, 页面不可同步 (共享控制的观察面不可用, 关页必然被拒) 时停掉会话, 连 Agent Window 与其中的标签页一起收掉 — 还有请求在等这个会话时只标记待回收, 由下一次取页前轮换. 会话只在实体消失或扩展断连时重建, 单个动作被拒直接上报; cookie 写入失败只冷却该组合, 不换会话也不永久放弃. 没有 cookie 与请求头注入, cookie 只能在目标域上用页面上下文写入; 扩展注入的样式节点在返回前剥掉. 浏览器侧只有事件式等待, `wait-for-navigation` 等的是之后的生命周期事件, 导航里等静默又会把提交与静默绑进同一个时限, 所以 bsk 不提供网络静默等待, 需要就绪时传 `wait_for`. 连接多个或扩展与 daemon 版本不匹配时探测即判不可用; 协议下限在宿主 Job 受限时探测不到, 要等前台 daemon 起来才生效 — 该场景由后台自己拉起 `bsk daemon start --foreground`, 进程随服务结束.

改用浏览器的来源 (auto 切换后或 always) 实际入口不是 `base_url` 时必须覆盖 `check_connectivity` (如 minnano 探测 `search_result.php`), 否则首页可达会掩盖入口不可达. 插件来源没有浏览器入口, 始终使用 HTTP. `browser` 可选依赖不随 Docker 与桌面打包分发, 这两处只能用 `solver`, 或由用户自装 `bsk` 与浏览器扩展.

## 外部 API 读模型

评分量表由来源声明: `MediaMetadata.score` 是站点原分, `score_max` 是它的满分 (缺省按十分制); 聚合据此换算为十分制后写入 `scores`, `raw` 保留原分与满分. 新来源必须声明与本来源页面一致的满分, 否则评分会按十分制原样入库. `score_count` 是评分人数, `None` 表示来源不提供, 非正数在模型层归为 `None`; 综合评分据此加权, 来源能取得人数时必须填写. GraphQL 对未知字段整条查询失败, 请求字段名须与对应接口一致 (数字版 `total`, TV 接口 `reviewerCount`).

外部站点的 schema 不受本项目控制, 字段可能为 null. 预定义模型并用校验器解析的响应一律继承 `models.py::ResponseModel`: 校验前丢弃 null, 落到字段默认值, null 与字段缺失等价. 默认值因此必须表达缺省: 集合用空集合, 可选对象与可空标量用 `None`; 数值字段的 `0` 若本身是合法取值 (评分等), 默认值必须改用 `None`. 逐字段读取、不建模型的响应不受此约束.

## 新爬虫接入

1. `enums.py` 加 `SiteName` (frozen dict 加载时按代码枚举补默认槽, 见 [config.md](config.md)).
2. 影片: `crawlers/sites/{site}.py` 实现 `profile` + `_search` / `_scrape` (或 override `fetch`); 演员: `crawlers/actor/sites/{site}.py`, `profile()` 声明 `capabilities` 与 `genders`. 共用同一套接口或 CMS、只差番号形态与厂牌名的站群收在一个模块里 (`official.py` 用表, `d2pass.py` 用子类), 不按站拆文件. 消费 language 的影片爬虫在 `traits` 声明 `multi_language`, 需要文件指纹的声明 `uses_file_hash`; 测试须覆盖番号有无短横线两种形态.
3. 导出后 `registry.register` / `actor_registry.register`. 双料站两个类用同一 `SiteName` 各注册一次; 不允许修改 `site_roles` 常量. 演员 `register` 顺序即默认 `profile_sites` 优先级. 需要 cookie / token 时给 `SiteConfig` 加字段.
4. 加 TOML 用例 (见 [crawler-testing.md](crawler-testing.md)) 并 `just test`.

长文本字段 (`plot` / 演员 `overview`) 由来源产出: 维基来源拼装导语与人物 / 简历类章节, 其余多为上游原文; HTML 片段、实体、异体空白由聚合输出统一归一, 契约见 [data-model.md](data-model.md). **爬虫不得自行 unescape / 转义 / 转换行** — 这样会让归一退化成二次解码.

## 特殊数据源: r18.dev 离线 PG 镜像

`src/amane/crawlers/r18dev/` + `sites/r18dev.py`. r18.dev 不提供逐番号 HTTP 接口, 而是发布完整 **PostgreSQL dump**; dump 是 PG 专用 (COPY / Identity / 角色系统), 无法转为 SQLite, 因此使用独立的只读 PG 镜像: 用户自备 PG 实例并提供连接串 (`hot.r18.dsn`, 需 CREATEDB / CREATEROLE), 项目负责建库 / 导入 / 原子换名 / 创建只读角色. 该库不纳入 Alembic (外部只读镜像, 见 [database.md](database.md)); 配置在 Hot, 修改 dsn 经由 `AppRuntime.apply_rebuild()`.

`R18DevCrawler` override `fetch()` 用 SQL 替代 HTTP 两步; 只读 `R18Database` 由 `CrawlerFactory` 构造期特判注入. PG 未配置或镜像未导入时 `fetch()` 返回 `None`, 不中断多源聚合.

**固定 SQL 契约, 不映射全表**: r18 schema 不受本项目控制, 列可能随时变更, 因此用**固定显式列 SQL** 作为与 r18 schema 的唯一契约 (只点名用到的列), 某列变 NULL / 缺失降级为空而非崩溃. `R18Repository.schema_probes()` 提供与运行时**同源**的探针 SQL, 导入器用它校验刚导入的临时库; 任一探针失败则拒绝原子换名, 线上停留在上一个 good 版本.

**导入流程** (`importer.py`, 经 `TaskType.R18_IMPORT` 由 worker 非内联执行): HEAD 探测 ETag → 与已导入版本比对 (相同则跳过) → 下载 → gunzip → 写入临时库 (`psql -f` 子进程) → schema 探针校验 → DROP 旧库 + RENAME 临时库 → 创建 / 授权只读角色. 依赖外部 `psql` (容器需 `postgresql-client`). **定时导入无专属配置**: 通过 Schedule API 手动创建 `r18_import` 例行任务, 与 cleanup / upscale 无区别.

**同号配信 / 通販两条**: 同一番号库里有 `service_code` 为 digital 与 mono 的两行时都取 (`repository.py::pick_rows`: 配信行为主, 通販行补实体发售日与封面, 封面通販排前), 不再按日期最新碰巧取一行; 导入器在换名前补建 `upper(dvd_id)` 表达式索引, 没有它 `find_video_rows` 是全表扫描.

**番号 → content_id 匹配**: r18 主键是 DMM `content_id` (`midv00123`), 输入是标准番号 (`MIDV-123`), 当前为基础实现 (dvd_id 精确 + content_id 三种零填充变体). 检索类查询的扩展点在 `R18Repository`, 不影响爬虫接口.

**图片 URL 补全** (`mapper.py`): dump 中所有图片 URL 均为无域名、无扩展名的相对路径, 映射层负责补全并生成剧照全量列表; 单图标记见该文件, 域名与路径改写见下节.

## 实体发售日与配信日

`MediaMetadata.release_physical` / `release_digital` 由来源按各自日期含义声明, 无从区分的来源只填 `release`; 聚合沿 RELEASE 链各自取第一个非空值, `release` 实体优先, `field_sources["release"]` 指向给出该日期的站 (`aggregate/engine.py::_resolve_release_dates`). DMM 同号的配信页与通販页两页都抓并合并 (`sites/dmm.py::merge_digital_mono`): 通販页只补充, 失败回退配信页, 通販 cid 去掉厂商前缀后须与检索番号精确相等才合并. 旧 NFO 比对里发行日期不进大模型, 规则见 `aggregate/reconcile.py::compare_release`.

## DMM 图片 CDN

`pics` (标准) 与 `aws` (高清) 存同一份文件的两套路径: `mono/movie/` 下 pics 多一层被 CDN 忽略的分类目录 (`adult` / `japanese`), aws 只接受省去该层的路径, 其余分类 (e-book 等) 没有 aws 副本. 地址上的缩放查询串会让 aws 返回缩略图, 一律去掉; 规则在 `sites/dmm_cdn.py`, 由 DMM 详情页与 r18 dump 共用, 候选按高清在前、标准兜底排列.

**aws 地址多数柜台本来就给**: digital / FANZA TV 的接口直接返回, 月額 (見放題) 页面在样品图块里引用封面与剧照, 两者原样使用, 不再追加推导的地址. 只有通販 (mono) 与レンタル页面从不引用 aws, 高清地址在那里只能由 pics 地址推导; 检索优先选配信条目, 落到推导这一支的是没有配信条目的纯 DVD 片.


后续项 (本轮未做): 浏览器渲染路径的 Set-Cookie 回写与 `add_cookies` 覆盖会话 cookie、solver 返回 cookie 的采纳; 熔断的半开探测; 日志脱敏 (L4 以外的来源异常文本).
