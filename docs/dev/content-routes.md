# 类型路由与站点特性

> 默认 `content_routes` 的取舍、各源覆盖与站点特例. 资格真值 / `field_priority` / `field_blacklist` 编译见 [config.md](config.md), 建图见 [task-system.md](task-system.md). 成员与顺序以 `config/manager.py` 的默认表为准, 本文不列出.

站点可被搜索命中, 不构成纳入默认路由的条件.

## 原则

- 厂商官网靠前, 其后是 DMM / MGS 等权威图文, 再是 JavLibrary、综合索引. 取值顺序即来源顺序, 同时决定旧 NFO 与网上不一致时谁的值生效.
- 默认表不含 `local_nfo` (视频旁的 NFO 可能是 amane 自己写的, 不当来源回灌); 用户可把它拖进列表, 不在列表里时旧 NFO 排在最后.
- 厂牌站若对不匹配的番号仍发 HTTP, 不纳入默认表 (用户可按前缀自行加); giga / prestige / mgstage 与片商官网按番号前缀路由, 前缀不符不发请求, 因此在默认表内.
- 未配置即立即返回 `None` 的源 (theporndb 无 token、r18dev 无 PG、official 前缀未命中) 可以排在链尾.
- 会把无关番号拼成「看起来像详情页」的站不纳入默认表.
- **日文口径字段不取罗马字**: `field_language` 为 jp 的导演 / 系列 (`aggregate/engine.py::JP_PREFERRED_FIELDS`), 沿字段链取值时纯拉丁字母的候选 (`utils/language.py::is_romanized`) 排到所有含日文的候选之后; 链上没有含日文的写法时才用它, 并在 `field_notes` 记 `romanized_only:<来源>`. 判据是同一字段有没有别的来源给含日文的写法, 不是候选自己是不是拉丁字母. 演员走名单合并、片商 / 发行商按中 > 英 > 日取, 都不在此列. 简介目标语言为日文或中文时, 纯拉丁字母的简介不算合格候选 (`acceptable_text`), 第三段兜底之后仍为空才用它 (`_fill_foreign_only_plot`, `field_notes` 记 `foreign_language_only:<来源>`, 兜底站只在允许补简介时参与).

## 类型取舍

类型表示路由归属; 無修正由类型或文件的无码标记判定.

| 类型 | 意图 | 不纳入默认表 |
|------|------|----------|
| censored | 片商官网与按前缀路由的专属站 → FANZA / MGS → r18dev → JavLibrary → JavBus / JavDB; 默认首选 DMM (`preferred_sites`), 简介与标签不在 `preferred_fields` 默认里, 仍按本路由片商官网优先 | iqqtv (每部有碼片都会请求中文站; 需要时加入本路由再把 `field_priority.title` 提前); kin8 等对任意番号发 HTTP 的单厂牌站 |
| uncensored | 无碼专站在前, 有独立无碼区的索引在后 | — |
| fc2 | 官方电子市场 → 专用索引 → javdb 分类 → BT 与在线看索引 | fc2club (跳转镜像不稳定) |
| chinese | 有國產区的中文站第一, 综合 / BT 兜底 | javdb 当第一源 |
| amateur | MGS 第一; FANZA 有素人频道; 数字开头的 DVD 番号 (`24ID-017`) 按番号先归这一类, 靠 r18dev 认; (fork) DMM / r18dev 有普通商品时改为有码; javbus 首页能见到 `300MIUM-*`; 链尾是 JAVStash | — |
| western | TPDB 第一 (需 token 才真正请求); 有歐美分类的索引排在链尾, 其后是 StashDB (需 key 与用户名) | javbus 欧美域 (目录空); 不实现该域爬虫 |
| hentai | getchu 对路径关键词分类的里番第一; DMM 动画 / 同人; javdb 兜底 | getchu 商品是数字 id 不是 JAV 番号, 仅因路径分类而纳入此链 |

## 综合索引

**javdb.com** — 导航分有碼 / 無碼 / 歐美 / FC2 / 動漫, **没有国产分区** (个别国产厂当日本片商收录, 热搜有「麻豆」, 不是独立目录). 搜索带 `locale=zh`; **无码条目与其演员档案要求登录**, 搜索另按 IP 限次, 两种情况都整页渲染登录页并按 `login_required` 上报; 有码详情页公开, 不受限次影响; 几乎所有类型的默认成员; 默认 `use_proxy=True`, 部分网络会命中版权地域拦截页. 它是独立层而非 FANZA 的镜像: 中文 `current-title`, 隐藏 `origin-title` 来自零售目录 (爬虫不取); 社区评分非 FANZA 店评; 封面在 `jdbstatic.com` (通常重编码); 片商名跟官网英文商标. **不解析 plot.** 欧美条目年份有 2 位与 4 位两套写法, 同一检索词只命中其中一套.

**javbus.com** — 有碼首页、無碼 `/uncensored` (日期番号风格); 有碼首页会混素人号. 搜索回退带 `parent=ce`, 无碼主要靠 `/{number}` 直达. 有碼详情 `extrafanart` 热链 `pics.dmm.co.jp`, 发行日与 DMM 配信日相同, 片商用 DMM 日文名. 封面与海报按根一一对应: 有码 `/pics/cover/` → `/pics/thumb/`, 无码 `/imgs/cover/` → `/imgs/thumbs/` (目录是复数); 跨根拼出的地址是另一部作品的海报且照样 200, 不能回退; 图片校验同源 Referer (见 [crawlers.md](crawlers.md)). **不解析 plot**; 无碼是另一套目录. 欧美入口指向 `javbus.org`: 正文可以是字面 `404`, 关公告后没有影片网格, `javbus.hair` 证书无效 — **欧美目录不可用**, 不允许放入欧美默认路由.

**freejavbt.com** — 显式分有碼 / 無碼 / 歐美 / FC2, 首页还有「國產」「成人動畫」. 覆盖最宽的 BT 向索引, 元数据质量一般, 适合排在链尾; 详情页按语言前缀 (`/zh` / `/en` / `/ru`) 给同一份内容, 栏位没有片商与发行商. 站内把素人日期号的 `_` 写法重定向到 `-` 写法的另一部 (一本道 → 加勒比), 检索页两种写法各列一张卡片.

**avsox.shop** — 日本无码情报站. 同源 AVMOO = 有碼, AVHEAT = 欧美 (`avheat.shop`), 项目只接入 AVSOX. 搜索对有无短横线都能命中, `_` 与 `-` 是两部; 对不上不取首条. **同一 `MMDDYY_NNN` 号在该站并存多个厂牌的作品** (一本道 / カリビアンコムプレミアム 等, 应答的 `from` 字段给出出处), 而检索应答不区分厂牌, 爬虫取第一条精确命中, 因此写进的可能是别的厂牌的同号作品 — 即 #773 的错配来源. 该站对这些厂的 `sampleLarge` 恒空, 预告片只能由官网补.

**d2pass 家族 (1pondo.tv / caribbeancom.com / 10musume.com / pacopacomama.com / muramura.tv)** — 同一运营方的五个无码厂牌官网, 内容自产, 不是 FANZA 或索引站的镜像. 番号都是日期号, 各厂牌写法不同: カリビアンコム 用 `MMDDYY-NNN`, 一本道 / パコパコママ 用 `MMDDYY_NNN`, 天然むすめ 用 `MMDDYY_NN`, ムラムラ 用 `MMDDYY_NNN(N)`. **同集团的日期号会跨厂牌撞号** (实测 一本道 ∩ パコパコママ = 11 条同号不同作品, カリビアンコムプレミアム 命中 一本道 编号 28%), 因此爬虫按形态分流, 形态不符时不发 HTTP — 单厂牌站「对不匹配番号仍发 HTTP」的顾虑在这里不成立. 形态相同的几站 (一本道 / パコパコママ / カリビアンコムプレミアム) 无法靠番号区分, 归属即由路由顺序决定; カリビアンコムプレミアム 因此不纳入默认表. 同号多条目本身由 #556 跟踪, 接官网不解此根因. 字段与索引站重复, 增量是**预告片** (全部五站都提供 240p–1080p 档) 与更完整的剧情; カリビアンコム 取页面声明的完整样品, 早年条目没有样品, 不按命名规则构造地址. 竖版海报只有 一本道 / 天然むすめ / カリビアンコム 有, 按命名推导, 取不到时回退详情缩略; パコパコママ / ムラムラ 是正方形缩略, 由刮削流程裁切. 剧照取公开样本: 会员样本不取, 站点未声明的张数不推测; 早年条目与现行条目分属两代接口, 由详情声明的标志择一. カリビアンコム 页面是 euc-jp, 爬虫按该编码取值; 其余四站的详情都是同构的 `dyn/phpauto` JSON, 共用 `sites/d2pass.py`.

**jav321.com** — DMM 目录镜像; 有碼与素人排链尾, 无无碼 / FC2 / 欧美入口. 检索是 POST `sn` 表单, 详情地址为站内 content id; 相近番号也会被重定向, 必须按详情页的 品番 确认. 信息面板首图是竖版缩略 (`ps.jpg` 或 Prestige 系的 `pf_o1`), 横版封面与剧照在快照序列: 首张是封面, 其余 `jp-N` / `cap_e_N` 是剧照.

**javlibrary.com** — 常命中 Cloudflare 等待页; 排在 JavBus 之前, 无结果时由后续来源补位.

**avbase.net** — 名单来自用户投稿而非官方; 受 Cloudflare managed challenge 保护, 指纹不过关即拦截. 不纳入默认表: 进入 `censored` 会让每次刮削多一次可能退化为浏览器 / solver 的请求.

**airav.io** — 中文标题补强, 不是国产分区; 国产路由里置于 iqqtv 之后, fc2 路由里链尾 (官方电子市场下架的作品只剩这类索引站收录); FC2 番号站内恒写 `FC2-PPV-<id>`, 检索词用该写法; caribbeancom / 1pondo / 10musume / pacopacomama 会在番号前加来源名 (可带前导 `_`, 其后可接 `_` / `-` / 数字), 检索词先按原样、未命中再按剥除后的番号尝试, 比对与取值都按来源名 + 番号处理, 入参带来源名时要求同一来源名; 裸入参不限定来源名, 同号多厂牌按检索顺序取首个 (#556).

**iqqtv** (`iqqbl.com`, 站方轮换域名) — 导航有國產区 (爱豆傳媒、杏吧傳媒等, 不是 MD 号为主), 国产路由第一源; 爬虫带 `/cn|/jp|/en` 语言前缀; 检索标题末段的番号也带来源名前缀, 按与 airav 相同的规则比对, 详情番号同样剥除.

## 类型专属 / 官方

**mgstage.com** (`adc=1` 通过年龄墙) — Prestige 集团素人站; 首页同时有 `ABF-*` (有碼号, 番号分类会判成 censored) 与 `300MIUM-*`. 素人路由第一源; 竖版海报由封面地址推导 (`pb_e_` → `pf_e_`), 页面不引用. 出演栏是站点代名 (名字后跟年龄与职业), 不写出演者 — 留给 javdb. 站内检索只做 token 前缀匹配, 多写的一段数字无法推导, 因此先查站点商品目录, 未收录才退到直连与尾号检索, 见 [crawlers.md](crawlers.md).

**dmm.co.jp / FANZA** — 有碼权威源, 高清图, 字段齐全 (含 plot), 覆盖几乎全部有碼厂; 也是素人第二源, 动漫可排在链尾. 不是 FC2 / 欧美 / 国产站. 站点设置 `base_url` 只决定检索页 (`/search/`) 与连通性探测的主机; GraphQL 接口主机固定, 详情页主机取自检索结果.

**adult.contents.fc2.com** — 官方 FC2 电子市场, 商品 ID 纯数字; 元数据偏卖家自填, 但属第一方, 是 fc2 路由第一源.

**fc2ppvdb.com** — FC2 专用索引, 可能被 Cloudflare Access denied; 拦截后回退后续源. **fork 例外**: 该站已迁到 fc2cmadb.com, 来源 ID 仍是 `fc2ppvdb`, 由 `crawlers/sites/fc2cmadb.py` 实现 (Inertia 页面的首屏 JSON, 免登录, 每部 1 次请求, 默认每 5 秒一次). 取标题 / 卖家 (记片商) / 日期 / 时长 / 标签 / 封面, 不产出演员: 站内演员关联是会员可见的社区记载, 无依据字段, 演员名常是卖家噱头名, 只经 `FC2CMADBCrawler.community_actresses` 在登录后按番号另取, 不进字段链 (见 [community-cast.md](community-cast.md)).

**fc2club.top** — 打开后跳转镜像, 不稳定, 不纳入默认表.

**getchu.com** — 美少女游戏 / 同人 / 动画周边, 商品是数字 id; 里番靠路径关键词分类, 所以是里番第一源.

**h4610.com / c0930.com / h0930.com** — 同模板三站 (エッチな4610 / エッチな0930 人妻 / エッチな0930 熟女), 无码路由成员。番号须带 `H4610-` / `C0930-` / `H0930-` 前缀, 裸站内 id 不发 HTTP; **同一个 id 在三站是三部不同作品**, 归属只由前缀与路由决定, 不允许跨站重试。不存在的 id 回 302 到首页 (200) 而非 404, 命中由页面自报的 `movie_id` 确认。页是 euc-jp 静态 HTML + schema.org `Movie` JSON-LD (与同集团 d2pass 站群的 `/dyn/phpauto/` JSON 接口不同, 该接口在这三站 404); 站点无系列字段, 简介是站点截断的摘要。

**heyzo.com** — 单厂牌无码自营, 无码路由成员。番号 `HEYZO-NNNN`, 站内 id 严格 4 位补零, 少位或多位都不拼地址; 旧路径 `/moviepages/<id>/index.html` 一律 301 到 `/movie/<id>`。站点在 Cloudflare 后但**不做挑战**: 缺 `Accept` 头时 Apache 直接回 404, 补上即 200, 判定浏览器与否只看这一个头。页无 JSON-LD, 标题 / 简介 / 封面 / 预告片取 `og:`, 出演与日期 / 标签按「标签文字 + 相邻兄弟」定位, **不锚定带构建哈希的 CSS-module 类名**; 新条目把「配信日」换成「配信期間」(区间)。未知 id 的 404 页也带 `og:title` / `og:description`, 因此以只有条目页才有的 `og:image` 判定命中。预告片是 HLS 单档; 页内无时长字段, `runtime` 恒为空。

**kin8tengoku.com** — 单厂牌, 不纳入默认表. 番号 `KIN8-####` 的类型归欧美链 (第一源 theporndb, 按 4 位 `movie_id` 对齐其 `external_id`), `release` 恒为空; 番号须带 `kin8` / `kin8tengoku` 前缀, 数字段 1–9999 补零为 4 位拼详情页, 越界或无前缀不发 HTTP. 页是 Next.js 应用, 可解析的只剩 `og:` 元标签与 CSS-module 类名.

**theporndb.net** — 欧美路由第一, 与演员爬虫共用 `site_config.api_token`, 无则两者直接 `None`. 影片走 REST (`api.theporndb.net`), 演员仍走 GraphQL; 该面是自研的 stash-box 兼容层, 可空标注与上游不一致, 请求按最严、应答按最宽松形态解析. 一条目只在一个池, 按 `content_type` 只发判定得了的那个端点; `parse` 未命中时按 `external_id` 对同一批端点重查 (纯数字番号即场景的 `external_id`). 只有 censored / uncensored 有样本. 欧美日期号同查 movie 与 scene 两池: 同厂同日两边各有一条, 只查一池会命中错的那条; 同厂同日多条与 `external_id` 多条命中都用文件名做标题包含性校验, 不唯一即未命中.

**official** — Will / Outvision 官网集群; 前缀对不上不发 HTTP.

**faleno / dahlia / deeps / gloryquest / nagae / waap / mousouzoku / aurora / sod_select** — 单厂牌 (集团) 官网, 按番号前缀路由 (前缀表见 [crawlers.md](crawlers.md) 的「番号路由」), 前缀不在表内不发请求, 因此顺序排在 official 之后纳入 censored 默认表.
- faleno / dahlia 同属一个 WordPress `works` 主题 (共用 `sites/wp_works.py`), faleno.jp 兼发 maryGOLD 与 JimmyScandal, 发行商按番号前缀判定.
- **deeps.net** (DEEP'S) — `/item/detail.php?<小写番号带短横线>`, 静态 UTF-8, 无年龄墙. 不存在的番号回 200 与「この商品は廃盤もしくは存在しません」, 没有 `table.t1`, 以此判未命中. 出演栏是企划描述 (「本物素人娘50人」)、监督栏是制作公司, 都不写进 actors / directors. 封面 `img/<前缀>/<番号>.jpg` 是正反面合一的横版全封 (实测 1500x1000), 没有竖版正面, 只写 thumb. 预告只有 DMM litevideo 的 iframe 播放页, 不是视频文件, 不写 trailer_urls. 発売日是 DVD 发售日, 写 release 与 release_physical. studio 固定「ディープス」.
- **gloryquest.tv** (グローリークエスト) — `/item.php?id=<大写番号带短横线>`, 静态 UTF-8, R18 弹窗只在前端. 不存在的番号回 200 的空页 (标题、品番、简介全空, 封面 `/package/800/.jpg`), 以标题或品番为空判未命中. 旧作也是空页 (实测 `GVH-001`), 站内只留较新的作品. 封面 `/package/800/<小写无横线>.jpg` 是正反面合一的横版全封 (800x538); 页面上点封面只是把同一张图放大, 没有单独的背面或竖版地址, 只写 thumb. 无剧照、无预告. 発売日是 DVD 发售日 (release 与 release_physical). studio 固定「グローリークエスト」.
- **nagae-style.com** (ながえスタイル) — 作品页 `/works/<WP 数字 ID>/`, ID 与番号无关. 作品类型 `works` 没有开放 WP REST (`/wp-json/wp/v2/types` 只有 post / page / attachment / wp_block), 因此走站内检索 `/?s=<番号>` → 详情页, 两次请求. 检索是子串模糊匹配 (`NSPS-001` 会命中 `BNSPS-001`), 逐个核对详情页「品番」栏 (セル / レンタル任一与查询番号的前缀和数值一致), 最多核对 3 个候选, 候选先按缩略图文件名 / DMM 试看 cid 的前缀与数值与查询一致者排前 (模糊检索的排序不可信), 只收指向 `/works/<数字>/` 的链接; 检索结果只取 `#primary` 内的 `#works-list`, 侧栏的新着作品不算; 核对通过才返回详情页地址, 不回退首条. 日期先各自规范化再回退: release_physical 取セル発売日, 缺或无法解析时取レンタル開始日; BNSR 等レンタル品番前缀也在前缀表内. セル発売日 → release_physical, 配信日 → release_digital, release 取前者. 封面: 详情页主图 `<番号>-01.jpg` 是横版全封 (1280x855) 写 thumb; 预告同样只有 litevideo 播放页, 不写 trailer_urls; 竖版正面 `-02.jpg` 只在检索结果缩略图出现 (360x510), 写 poster. 站内检索是模糊匹配, 番号数字补到 3 位再查 (`NGVR-19` → `NGVR-019`). studio 固定「ながえスタイル」.
- **waap.co.jp** (ワープエンタテインメント集团: WAAP / ドリームチケット / NON / 光夜蝶 / WAAPサロン) — 页面 Shift-JIS. 前面是 CloudFront, 缓存键忽略查询串, 因此在路径后加 PATH_INFO 区分: 检索 `/work/search.php/<无横线番号>?key01=<同>&key02=&onrls=new&limit=15&pg=1`, 详情 `/work/item.php/<itemcode>?itemcode=<itemcode>`. itemcode 不统一 (`1DT-VDD050` / `DTSL001` / `ECB173`), 先检索 (`key01=SWD001` 能命中 `1DT-SWD001`), 取字母前缀与数值都与查询一致的 itemcode 再取详情, 每部 2 次请求. 不存在: 检索结果为空, 详情页没有「品番」栏 (均回 200). 站点只有「発売月」(年月), 模型没有只到月的日期, release 不写. 封面 `/hskhsk/itbig/<code>.jpg` 是竖版正面 (168x238) 写 poster, `/hskhsk/itsub/<code>.jpg` 是正反面合一的横版全封 (1000x673) 写 thumb, 剧照 `/hskhsk/SampleBImg/<code>_NN.jpg`. publisher 取レーベル, 为空取ブランド. 忽略 Set-Cookie. 限速: 站点层按站点设置 `rate_limit` (默认每秒 2 次, 写在 `_SITE_CONFIG_DEFAULTS`; (fork) 用户 2026-12-31 定保持), 请求经 `www.waap.co.jp` 主机门串行; 账号层无 (不登录); IP 层没有登记 (整站一份). 站点能承受的频率没核实 (站点说明、实测记录、用户原话都没有).
- **mousouzoku-av.com** (妄想族 / エマニエル / AVS collector's 三集团, 数百个厂牌共用) — `/works/detail/<小写品番无横线>/`, UTF-8; 不存在回 `302 → /404.html`, 不跟随重定向, 当未命中. 无导演、无系列; studio 取メーカー栏 (厂牌名). 封面 `…/<品番>pl.jpg` 是横版全封写 thumb, 剧照 `jp-NN.jpg`, 预告取 `data-movie-path` 的 DMM mp4 文件地址. 页面品番带 DMM 式前缀 (`33dpmx001`), 番号以地址里的写法为准.
- **aurora-pro.com** (オーロラプロジェクト・アネックス) — 年龄确认是两步会话 (同 giga): 请求 `/-/index/p/answer_yes=1/` 第一次只下发未确认的 `apse`, 带着它再请求一次才换到确认, 之后商品页才是正文; 否则商品页回 200 的年龄页 (`<title>` 含「年齢確認」). 会话是站点侧状态, 请求串行. 详情 `/shop/-/product/p/goods_id=<大写品番带横杠>/`, 不存在回 200 的「実行に失敗しました」页. 封面 `rsc.aurora-pro.com/rsc/imgs/pkg/<小写>/<小写>_open_xl.jpg` 是横版全封写 thumb; 剧照地址不在详情页内, 不写. 该站真实作品页文案不适合入库, 测试夹具是手作的最小页面 (只复刻 DOM 结构, 值虚构).
- **sod-select.com** (SOD select, SOD 系自营配信站, `sites/sod_select.py`) — 旧商品站 `ec.sod.co.jp` 已下线 (2026-12-18: 公共 DNS 无 A / AAAA 记录, 三个出口都是连接重置), 企业站 `www.sod.co.jp` 商品只有 FANZA / MGS 链接、没有简介且只列最新一天, 都不能按番号取. 检索是 `/show/<关键词>` (按标题 / 标签 / 品番分词, 卡片上有片名、没有品番, 排序不保证精确项在前). 按番号搜时番号被拆成词, 要找的那部常排不进前几条, 所以声明 `NEEDS_PARTIAL` (第二段执行), 先拿前面来源的片名搜: 卡片片名与它的二字组相似度 ≥ 0.6 的按高低最多取 3 个详情页; 较短一方不少于 8 个字且整个出现在另一方里也算够像. 没有片名、片名归一化后不足 4 个字、没找到或只找到特典版时退回 `/show/<品番>`, 取前 5 条; 有参照片名时同样按相似度筛, 去掉按片名核对过的之后一条都不够像就核对剩下里最像的 2 条, 全部卡片相似度都是 0 (多半是别的语言) 时按没有参照片名取前 5 条; 按片名已找到特典版而番号搜索请求出错时就用特典版. 一部片最多 10 次请求 (两次检索 + 3 + 5 个详情页). DMM 没有片名、标题链在第二段的 `official` 处中断时, 引擎把第一段其它来源的片名带给第二段. 详情页是 `/video/<id>/`, 核对页面自报的品番 (特典版品番带字母后缀如 `START-511-V`, 普通版优先, 只有特典版时取它并去掉后缀), 没有对上的为未命中. 无需 cookie (年龄确认是前端弹层). **站点自己对标题与简介也用「〇」打码** (有的片明文有的打码), 所以它只在个别片能当明文证据, 不能当全面的明文来源. 前缀表是手工整理的 (见模块注释), 漏掉的用 `extra_number_prefixes` 补. 不写发售日 (页面的「出品日」是上架日).
- 片商官网 (deeps / gloryquest / mousouzoku / aurora / waap) 共用同一道认错片防护: 站点可能把入参转到相近番号的另一部, 因此详情页自报的品番 (去掉开头数字段与补零后的前缀 + 数值, `parsing.prefix_digits`) 须与请求一致, 不一致或解析不到都当未命中 (返回 `None` 并记 warning). waap 的检索已按 itemcode 核对, 详情页再核一次; nagae 在检索阶段逐个候选核对.

**javstash.org / stashdb.org** (stash-box, GraphQL) — JAVStash 排在 censored / amateur / uncensored 链尾, StashDB 排在 western 链尾; 需 `api_token` 与 `api_user`, 缺任一项不发请求. 只提供标题、发行日、片长、片商、导演、标签与出演者 (含该片署名), 不取简介与图片. 规则与接口坑见 [crawlers.md](crawlers.md)「stash-box 来源」.

**hmv.co.jp** (HMV&BOOKS online, 零售站) — censored 默认表的最后一位, 低覆盖的兜底. 默认开 `on_demand` (用户 12-15 定接入; 放末位兜底、按需请求是实现上的选择; 默认值机制与 javdb / javlibrary 同, `_SITE_DEFAULTS_FILL_MISSING`): 前面的来源缺字段或没结果、且有可比参照时才在第三段请求, 不是每部都请求; 默认每 2 秒一次, 关掉「按需抓取」即每部都请求. 不是 `RESCUE` 兜底来源. 年龄确认 cookie 写在 profile, 空壳页按 `AGE_VERIFICATION` 失败 (不是未命中); 检索须去掉番号短横线, 商品页「カタログNo」与番号相同才采用; 不取 studio / publisher (站内片商栏是 HMV 的发行商); robots.txt 禁 `/async/`; 细节见 `sites/hmv.py` 的模块注释. 演员: 自成站点组 (`actor_merge.site_group` 默认按站名), 出演者只作佐证 (清单 A-39, `actor_merge.CORROBORATE_ONLY_SITES`): 只给别的来源也列了的人加一票; 单独列的人不进名单、记待审; 它的名单不当主选.

**r18dev** — 未配 PG 直接 skip; dump 图片补全后是 DMM CDN, 见 [crawlers.md](crawlers.md).

**prestige / giga** — 单厂牌; prestige / giga / mgstage 按番号前缀路由, 只对前缀表内的番号发请求, 因此纳入有码默认表, 见 [crawlers.md](crawlers.md) 的「番号路由」; prestige 的商品常只有同捆特典版 SKU (番号前带 `TKT` / `GOOE` 等前缀), 裸番号直连会落空, 因此先用站点全量 SKU 索引查同番号再挑裸番号版, 索引不可用时退回直连与站点检索, 见 [crawlers.md](crawlers.md) 的「来源自建索引」; **giga** 的检索与商品页要求年龄确认会话 (经 `/cookie_set.php` 领取) 与站内 Referer, 缺任一项都只回年龄确认页; 确认态是出站通道 cookie 罐里的一份会话, 未确认的请求会覆盖它, 因此该来源同一时刻只允许一个请求在途 (领取与取页都在内). **xcity.jp** 与 DMM 重叠且年龄墙严格, 不纳入; 检索与详情要求站内 Referer, 检索结果行没有品番, 只能按详情页确认.

## 兜底来源 (第三段, `rescue_routes`)

兜底来源不是 `content_routes` 的成员: 配置只存与默认值的差值, 用户改过任一类路由就会把整份 `content_routes` 落盘, 之后新增的默认站不会自动带上, 所以单独放在 `scraping.rescue_routes[类型]` (顺序 = 请求顺序, 缺的类型补默认). 路由落盘后新增的默认兜底站靠 `scraping.rescue_routes_seen` (界面隐藏的内部记录: 用户见过的默认站) 并入: 加载时默认里有、`seen` 里没有、路由里也没有的站插在默认顺序里它前一个已在路由里的站后面, 然后 `seen` 并上全部当前默认; 用户删过的站 (`seen` 有、路由没有) 不加回. 路由落盘时 `seen` 一并落盘 (即使等于当前默认), 旧文件没有 `seen` 时按 `_LEGACY_SEEN_RESCUE_ROUTES` (本机制上线前的默认, 不含 `wayback_mgstage`) 认定. 以后新增默认兜底站只改 `_DEFAULT_RESCUE_ROUTES`, 不要动 `_LEGACY_SEEN_RESCUE_ROUTES`. `content_routes` 没有这套机制 (旧配置落盘后新增的默认站要用户自己加进路由). 默认有码 `wayback_dmm → wayback_official → wayback_mgstage → avwiki → sougouwiki_film → minnano_film → avbase → javdatabase → avwiki_perfect → javtrailers → surugaya → jav321 → jptt → javten → avwikidb`, 素人 (`amateur`) 只有 `avwiki_perfect`, 其余类型为空.

- **avbase 在 `content_routes` 里也会被挪走**: avbase 声明了 `RESCUE` (且只补演员与厂牌), 路由里写了它与写了其它带 `RESCUE` 特性的站一样, 被挪到第三段 (去重保序), 不再作为主路由的一员参与字段链.
- scrape handler: 兜底列表 = `rescue_routes[类型]` + 路由里带 `RESCUE` 特性的站 (去重保序); 主路由去掉后者再 `compile_priority`; 兜底站的爬虫另用 `get_crawlers` 取. 旧 NFO 窄化重聚合不跑第三段.
- `field_priority` 里出现兜底站: 忽略. `field_blacklist[字段]` 里列了某兜底站: 它不能补该字段. 条目锁定字段同样不补.
- **wayback_mgstage** 补片长, 别站都没有简介时补简介 (按需: 片长对不上文件且 mgstage 没有结果时才请求). **wayback_dmm / wayback_official** 补主要的简介、剧照、标签、レーベル、日期; **avbase** 补演员 (非男优) 与厂牌 (publisher). **avwiki / sougouwiki_film / minnano_film** 各自声明 `rescue_fields`: avwiki = 标题、发售日、演员、片商、发行商、竖版封面、缩略图; sougouwiki_film = 标题、发售日、演员; minnano_film = 标题、简介、发售日、时长、演员、导演、片商、发行商; **javdatabase** (追加在 avbase 之后, 兜底下架片) 只补发售日 / 片长 / 封面 (站内全是英文, 不补标题、片商、演员); **avwiki_perfect** (追加在 javdatabase 之后, 素人兜底链里唯一的来源) 只补演员 (按「品番前缀 → 厂牌页」查 MGS 素人品番; 页面上标「?」「？？？」的名字不当确定值; 不使用站内检索, 见 crawlers.md); **javtrailers** (追加在 avwiki_perfect 之后) 补日文标题、发售日、时长、导演、片商、系列、演员 (日文名)、封面、缩略图、剧照、预告 (按检索取 DMM cid 页; 标 nowPrinting 的不给图, 只取日文标题; 见 crawlers.md); **surugaya** (追加在 javtrailers 之后; 駿河屋, 要日本出口) 补标题、片商、发售日、演员 (日文名)、简介 (只有备考写的是作品简介时才补, 中古商品的状态说明不算)、竖版封面 (见 crawlers.md); **jav321** (追加在 surugaya 之后) 补简介, 名单为空时补演员; **jptt** (追加在 jav321 之后) 只补缩略图 (演员一致即算同一片, 见 crawlers.md); 默认顺序见 [crawlers.md](crawlers.md); 全部请求并互证后才采用. 机制见 [crawlers.md](crawlers.md) 的「兜底来源」.

## 官网与 FANZA

制作委员会把包装文案 (日文标题、女优、类型、时长) 同时送到厂牌官网与 FANZA, 两套都不是从对方爬来的, 也不是超集:

- **厂牌官网** 只挂横版封面, 竖版按封面命名推导 (`-pl` → `-ps`, `_2` → `_1`), 哈希文件名无规律; slider 首张是封面, 其余是该厂牌自己的一套剧照, 只有一张图的总集编不走懒加载且没有剧照. 剧情与监督都有, 监督为空时部分厂牌写占位 `---`; 缺的是配信開始日、メーカー与评分.
- **FANZA (DMM)** 是最大数字分发柜台, 另叠零售层: 配信開始日、用户评分、独占 / 4K 柜台标签、竖版封面、样品图、预告、plot、导演.

同一番号的日期是 SKU 分层 (DMM / javbus 用配信開始日, official 用発売日, javdb 自选一个零售日), 三者不必相等. **权威图文采用 DMM; 官网在需要厂牌摄影或発売日时具有独立价值.**

## 索引站来源关系

**javbus** 是 FANZA 目录映射 + 磁力; **jav321 / r18dev / 多数 javlibrary 类站** 是同一 FANZA 目录的镜像或离线快照; **javdb** 见上文独立层. 中文站 (iqqtv / airav) 有自己的剧情翻译, 底本仍是日文柜台文案. 综合索引 javdb / javbus **不解析 plot**, 长简介来自柜台、中文站与专用源.

## 覆盖缺口

**javdb 国产**: 国产路由以 iqqtv 为第一源, javdb 只当搜得到就用的兜底. **javdb 欧美**: 欧美不是主库存, 编号形态与 JAV 番号不同, 地域拦截时无法核列表; 欧美默认第一源为 theporndb, 未接入的 AVHEAT 优先级仍低于它.
