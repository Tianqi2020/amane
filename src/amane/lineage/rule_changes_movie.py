"""(fork) 影片规则变更的登记数据 (``lineage/rule_changes.py::RULE_CHANGES`` 展开这里的行).

**改了下面 ``MOVIE_RULE_PATHS`` 里的文件就要在 ``MOVIE_RULES`` 末尾登记一行** (编号 ``PR<号>``、合入时刻 UTC、合入提交、标题);
确实不改变已有影片取值的 (纯重构、日志、界面) 在 PR 正文写一行 ``rule-change(movie): none <理由>``. CI 由
``scripts/check_rule_registration.py`` 检查. 开发版启动时发现还没重跑过的登记就排一次离线重算并自动采用
(``handlers/rule_rerun.py``).

只放纯数据、只用标准库: CI 脚本不装依赖, 直接执行本文件取路径.
"""

from __future__ import annotations

MOVIE_RULE_PATHS: tuple[str, ...] = (
    "src/amane/aggregate/",
    "src/amane/crawlers/",
    "src/amane/handlers/",
    "src/amane/media/",
    "src/amane/llm/",
    "src/amane/lineage/image_drift.py",
    "src/amane/lineage/recompute.py",
    "src/amane/utils/text.py",
    "src/amane/utils/plot_notices.py",
    "src/amane/utils/language.py",
    "src/amane/data/",
    "src/amane/parsing/",
    "src/amane/reviews/rejudge/",
    "src/amane/db/series_census.py",
    "src/amane/db/repos/series_namesakes.py",
)
"""影响影片取值的规则所在 (前缀匹配). (12-21 审计) 逐文件列漏了不少 (封面 / 剧照 / 部件、沙盒、共演名单、系列与标签相关、``media/``、模型裁决等),
改成目录级覆盖 + 下面的显式排除: 新文件默认算规则文件, 确实与影片取值无关的才进排除表. ``db/series_census.py`` 决定系列闸拿什么佐证, 系列取不取看它; ``series_namesakes.py`` 决定同名系列写成什么."""

MOVIE_RULE_DIRS: tuple[str, ...] = (
    "src/amane/aggregate/",
    "src/amane/crawlers/",
    "src/amane/handlers/",
    "src/amane/media/",
    "src/amane/llm/",
)
"""会影响影片取值的目录: 测试 (``tests/lineage/test_rule_paths.py``) 逐个文件核对, 每个文件要么命中规则表要么命中排除表, 排除表里不能有对不上任何文件的陈旧项."""

# 排除 (正则, 对路径 ``search``): 系列清单 / 演员资料 / FC2 社区记载另有各自的重跑入口; 分类 (系列 / 片商 / 厂牌 / 标签 / 导演) 的规则归 ``rule_changes_facet.py``;
# 其余是与影片取值无关的任务、传输、界面支撑文件. 与影片取值有关的文件不要加进来.
_HANDLERS_OTHER = (
    r"__init__|_common|models|protocol|actor_\w+|facet_\w+|series_folder|"
    r"discard\w*|delete|duplicates|scan_duplicates|scan_invalid|duration_review|file|file_marks\w*|forum_search|javlibrary_\w+|legacy_cleanup|"
    r"name_localize|nfo_field_sync|nfo_follow|series_classify|series_mask_naming|series_official_names|series_overlap|nfo_rating|nfo_tag_repair|outputs_\w+|performer_flag_sync|compilation_sync|poster_upscale|upscale|semantic|test_mode|"
    r"unresolved|untouched_context|video_info_backfill|sources_backfill|sources_pages_check|rule_rerun|recompute_pool|review_\w+|"
    r"cooldown_retry|budget_retry|retry_steps|rescue_\w+|lineage_backfill|source_gap\w*|javdb_preview|archive_gap|birthday_placeholders|organize_\w+|multi_version|op_recovery"
)
MOVIE_RULE_EXCLUDES: tuple[str, ...] = (
    r"_series\.py$",
    r"/actor/",
    r"fc2cmadb",
    rf"/handlers/(?:{_HANDLERS_OTHER})\.py$",
    r"/crawlers/(?:block|connectivity|host_gate|http|login_form|login_probe|priority_lock|queue_clock|factory|registry|r18dev_version)\.py$",
    r"/media/(?:file_type|video_probe|nfo_backup|trailer_retention)\.py$",
    r"/llm/(?:availability|claude_cli|coalescer|facet_dedup|failures|genre_judge|local_service|model_switch|protocol|retry|series_kind|"
    r"service_detect|service_guard|service_process|shared_slots|translation_log|cache)\.py$",
)
"""前缀命中后再排除的 (正则, 对路径 ``search``)."""

# 编号, 合入时刻 (UTC), 合入提交, 标题. 按合入时刻排, 新登记加在末尾. 编号全表唯一: 同一个 PR 也登记了演员规则的, 影片这条加 ``-movie``.
# fmt: off
MOVIE_RULES: tuple[tuple[str, str, str, str], ...] = (
    ("PR266", "2026-12-17T02:09:52Z", "ec6a5775", "三层缺口 PR-B: 离线重算、NFO 依据与过期检查、r18dev 重查按 content_id"),
    ("PR267", "2026-12-17T03:26:04Z", "2a5ae9a2", "第九批：同番号选错片、图文混刮、审计修复、演员规则、缺图兜底"),
    ("PR272", "2026-12-17T08:31:18Z", "ad921c57", "片长核对认 MGS 配信片长, 新增 wayback_mgstage 兜底来源"),
    ("PR270", "2026-12-17T13:12:12Z", "54106438", "演员冲突只看网上来源: 旧 NFO 不作依据、独有的人去掉不转待审、括号旧名与写法取多数、网上没有名单留空并标演员不详"),
    ("PR273", "2026-12-17T13:41:02Z", "df78d7ea", "封面横竖规则: fanart 主选优先横图、核对只比同类图、同片合成一张待审卡"),
    ("PR277", "2026-12-17T15:18:17Z", "39c60840", "MGS 片长后续: 兜底路由并入新增默认站、旧版 MGS 页标题、存档取页网络错误换出口"),
    ("PR278", "2026-12-17T15:37:57Z", "3e0b91a3", "第十批: 离线重算误伤修复 (兜底站快照/so 后缀/比较口径/离线采用/译文缓存)"),
    ("PR276", "2026-12-17T16:14:47Z", "01188111", "fix(dmm): 蓝光 / 租赁商品不当普通版 (SNIS-166 / ABP-937 / MUGE-003)"),
    ("PR282", "2026-12-17T17:36:34Z", "c0a702f7", "同步上游 v0.33.1"),
    ("PR284", "2026-12-17T19:24:12Z", "b9a592c2", "发行日期相差一年以上先看文件片长; 封面核对 / 重审去掉占位图候选"),
    ("PR286", "2026-12-17T20:06:24Z", "1a293933", "fix(costar): 共演名字统一清洗 (括号分类、・拆分、ほか、男优跨片证据)"),
    ("PR287", "2026-12-18T00:50:53Z", "8b081276", "封面比对: 横图加中间半张视图; javdb 水印候选排后、带水印的本地副本不出待审"),
    ("PR291", "2026-12-18T01:08:53Z", "301a1b66", "fix(costar): 括号全名当名字、受保护男优转待审、字母标记丢弃"),
    ("PR288", "2026-12-18T01:30:19Z", "48f472f0", "fix(dmm): 廉价再发版 (アウトレット / so) 不当普通版; 封面重审按多数调主选 (GVG-450)"),
    ("PR296", "2026-12-18T01:39:19Z", "a43a6c32", "第十一批: 同号挑片、身份判定修正、离线重判、取消标签"),
    ("PR294", "2026-12-18T02:25:18Z", "0ff35c22", "feat: 接入 JAVStash / StashDB (stash-box) 影片与演员来源"),
    ("PR297", "2026-12-18T03:23:07Z", "d0f13ea3", "fix(costar): 聚合读快照时清洗演员名 (修待审重审死循环)、年份括号不当别名"),
    ("PR295", "2026-12-18T03:43:41Z", "19fdb898", "刮削优先用已核实的 content_id、r18dev 重查页面记录去重、论坛重试持久化与清晰度优先、百度网盘二维码转链接"),
    ("PR289", "2026-12-18T03:44:17Z", "35cebeed", "身份待审死循环: 站级存疑离线重判，不再无限 needs_rescrape"),
    ("PR293", "2026-12-18T05:13:29Z", "a713ccea", "fix(edition): 文件片长与特典版快照吻合时判特典版 (SDDE-733); 依赖 batch11"),
    ("PR302", "2026-12-18T18:27:05Z", "70f06573", "第十二、十三批：系列清单与系列名规则、版次修复与种类、减少人工审核、清除空条目、回到上一页、JL 角落小窗、Q207"),
    ("PR301", "2026-12-18T19:55:32Z", "a513ca94", "feat: 按指定网址刮削 + DMM 分卷剧照 (上游 PR #578 / #921 的 fork 写法)"),
    ("PR307", "2026-12-18T20:28:37Z", "2c5ea6cb", "feat: 影片版本识别与手动选择, 系列清单识别限定版并按类别显示非正片"),
    ("PR308", "2026-12-18T21:44:22Z", "815e3431", "第十四批：信息源与裁决证据（DMM 女优编号、Wikidata、AV-LEAGUE、SOD select、生日分档、打码与 LLM 证据）"),
    ("PR313-movie", "2026-12-19T02:58:25Z", "dd8d38a1", "第十五批：演员身份第二轮、同号撞片选边、JavLibrary 单命中复用与限速、分类整理与系列作品卡、站点设置逐项合并"),
    ("PR315", "2026-12-19T18:31:50Z", "eab7cc72", "第十六批：判断不再用旧 NFO、共演与演员资料规则、同号跨站一致性定片、界面与查重"),
    ("PR317", "2026-12-19T22:19:06Z", "310fd891", "fix(actors): 演员空条目随影片清理, 兜底互证与合并后重刮按同一人认"),
    ("PR316", "2026-12-19T22:48:58Z", "46528360", "fix: 补齐老片简介与演员来源并修复标签取值和括号角色名误判"),
    ("PR318", "2026-12-20T00:02:02Z", "bb331fbd", "分类取值收紧: 旧 NFO 不补厂牌导演、厂牌抄片商不采用、手动规则按比对键与一跳、系列截断残片、清旧排除标记"),
    ("PR319-movie", "2026-12-20T00:30:31Z", "12ef770f", "fix: 修正演员括号署名改名与共演漏补, 改名作废的待审项留记录"),
    ("PR320", "2026-12-20T01:17:39Z", "00d972b3", "fix: 权威站分歧按时长与多数定片并放行带卷号的系列名"),
    ("PR323", "2026-12-20T03:07:06Z", "6889822d", "标签收敛后一个不剩时按字段链换站, 补救任务不再把标签写空"),
    ("PR325", "2026-12-20T04:11:18Z", "71dffa46", "fix: 截断系列名让位给官网完整写法, 重算纠正记在被排除站名下的来源"),
    ("PR326", "2026-12-20T04:52:58Z", "582759e3", "fix(series): 竖版封面改用剧照并在 DMM 系列名被打码时仍能解析系列"),
    ("PR321-movie", "2026-12-20T05:32:26Z", "40fae85d", "fix: 泛称署名按全名认人, 去掉演员名年份括号, 全半角同名合并, 撤回过时待审"),
    ("PR328", "2026-12-20T06:32:30Z", "ee10142d", "feat(names): 名称中文版 (演员 / 系列 / 片商 / 厂牌 / 片名), 界面双语显示与 NFO 按字段选写"),
    ("PR329", "2026-12-20T06:40:42Z", "e605dd35", "fix: 只写名的官方署名按全名核对与替换, 存档剧照兜底按部放行"),
    ("PR331", "2026-12-20T14:05:01Z", "9569fc76", "演员 / 系列 / 版次 / 简介与身份核对规则修补"),
    ("PR334", "2026-12-20T17:36:34Z", "3aa7773e", "fix: 补齐下架片的封面与剧照并识别地区封锁页"),
    ("PR332-movie", "2026-12-20T18:17:27Z", "cb250a33", "fix: 演员展示名按 avbase 最新原创作品署名定、只写名空条目与共用别名的处理, 已保存的登录与站点出口不再被悄悄清空"),
    ("PR338", "2026-12-20T22:09:46Z", "42975dbb", "fix: 限定范围的重刮不丢兜底站补到的封面与剧照"),
    ("PR341", "2026-12-21T00:06:48Z", "a93db9f8", "fix: 简介不取罗马字译文、套话翻译前去掉, NFO 不写没拿到的图, 剧照只显示能加载的"),
    ("PR343-movie", "2026-12-21T01:35:36Z", "6a570334", "feat: 第十六批 任务与队列少白跑、登录与连接状态页、下载与论坛追踪、演员资料与共演人数核对"),
    ("PR347", "2026-12-21T05:47:59Z", "316ce189", "feat(recompute): 调模型的离线重算多进程; 采用与重算对简介译文同口径; 打码可全库判定"),
    ("PR351-movie", "2026-12-21T09:57:58Z", "e1e30a8e", "fix(actors): 审计修复: 共演名单 (sougouwiki 补人、兜底站快照名单外的人算缺口)、名字清洗与拆分、身份核对"),
    ("PR352", "2026-12-21T10:38:15Z", "", "影片按现行规则重算采用 (图片、打码、套话、身份冲突) 并在规则合入后自动重跑, NFO 不写已复制的链接"),
    ("PR354", "2026-12-21T16:13:21Z", "27dac8bb", "fix: 名字连写拆分不切括号里的分隔符 (修 #351 拆坏的别名注记); 认领任务的串行检查不随统计变慢"),
    ("PR355", "2026-12-21T16:25:00Z", "", "fix(actors): 括号里的「、」不再把「现名（旧名、旧名）」拆成两个演员, 读旧快照时接回已拆开的写法; 共演待审里的括号残段按缓存重算"),
    ("PR367", "2026-12-22T12:00:00Z", "", "第二轮审计修复: 系列只认官方 (官方没给时第三方的系列名要有官方同名系列才补认第一部: 与官方同名系列的片比同片商 / 同厂牌 / 番号前缀 (含满 999 换新前缀) / 同导演, 相似点 >= 2 直接取、1 个转人工审、0 个不取; 去掉「两个独立站一致」一条; 系列只有 1 部时未成系列, NFO 不写系列、整理按单集)、中字判定扩表、版次按片长选最接近的、旧 NFO 证人标记作废并改写、兜底类排除标记离线重判不放行、存档 MGS 页补空简介、打码残留每处有判定、译文保留片名式系列名、联网物化记录候选与图片摘要 (候选外的图不再反复重做)、剧照看正在用的首组; 弃置片的数据单独成一类 (默认列表与计数不含, 本机缓存打成 .internal, rar 旁放 .data, 可单独删除; 弃置不改影片取值)"),
    (
        "PR367-weak-alias",
        "2026-12-22T12:00:00Z",
        "",
        "署名只靠太短的别名归到演员名下, 而她的页面都不支持这部片 (不列、又比最早作品早一年以上) 的, 不归她; 共用艺名先按别的站给的括号写法认人 (在 PR367-actor 之后跑)",
    ),
    ("PR374", "2026-12-23T03:40:00Z", "", "系列: 官方系列清单按商品编号列有本片, 且系列名与第三方给的同名时直接取, 不再比相似点"),
    ("PR373", "2026-12-23T05:27:00Z", "", "剧照先取有大图的来源, 整组只有小样图的排后; 别的版次的剧照留作最后备用, 不再丢掉; 译简介时, 助词与词尾后面的 3 字平假名演员名也保护"),
    ("PR375", "2026-12-23T11:14:00Z", "", "译简介: 本片演员 3 字以上的平假名名一律保护 (前后连着别的假名也认), 不再把一个名从中间切开保护, 署名是旧艺名时按别名找演员, 留着占位符残片的译文不采用, 只作括号注释的演员名可省略"),
    ("PR376-movie", "2026-12-23T14:23:00Z", "", "演员名单: 只有 JavLibrary 列了、两个独立站的完整演员表都没有的人转待审, 不写入名单"),
    ("PR386", "2026-12-23T23:00:00Z", "", "系列: 配信行没挂系列的取通販行的, 数字开头的 DVD 番号也查 r18 镜像, 不同片商的同名系列分开存 (少数的一方带片商名)"),
    ("plot-notices", "2026-12-25T01:40:00Z", "", "简介去掉商品说明 (购买通知、画质宣传语、特典 / 重制版标注、与别的商品内容相同或删减的说明、前作链接、账号与耳机提示、虚构声明与观看提醒), 整段只有购买通知的不算有简介; 「豪華版」「完全版」不加特典版标签"),
    ("PR-recheck-backend", "2026-12-25T07:00:00Z", "", "被判为另一部片的站以前供的图片撤下; 第二层改记第一层原快照的哈希; 片长重挑与通販行不再钉住库里那一版, 单一网上来源不算身份核对; 「----」「<別ページ>」不当演员名 (sougouwiki 站内搜索要重新请求, 不在离线重算里)"),
    ("duga-cover", "2026-12-25T07:40:00Z", "", "同一张封面有更大的 DUGA 图时换成它, 来源标 duga; 换下的原封面没被排除时, 大图不因网址只在被排除站的快照里而撤下"),
    ("PR425-unmask", "2026-12-25T20:27:39Z", "", "打码还原: 项目符号、地名、型号、叠字不再填; 只露一个假名的交大模型; 单个字母打码接数字记为保留; 兜底来源整条对齐可作对照; 半角浊点合字; 词表补词并按全库重数"),
    ("PR425-images", "2026-12-25T20:27:39Z", "", "图片与预告片取值: 只有图床根地址、没有路径的网址丢掉; DMM 样式预告片网址里的编号与本片任何已知编号都对不上的不用"),
    ("PR425-aggregate", "2026-12-25T20:27:39Z", "", "影片字段取值: 截短的片名换完整写法; 抄片商名的厂牌在别处另有厂牌时不采用; 只有片长一致的同号另一部判为不同片, 库里的旧快照也核对; 旧 NFO 的放行记录作废; DMM 有普通商品的数字前缀番号不算素人; ながえ出租日不当发行日; DMM 重出盘换新的实体日在镜像留有原日期时记为再版日"),
    ("PR425-text", "2026-12-25T20:27:39Z", "", "简介声明再去三种文末写法 (特典附赠、星号框起的购买入口、特辑优惠入口)"),
    ("PR425-edition-match", "2026-12-25T20:27:39Z", "", "版次: 文件片长与某个来源对得上的就是那个版次; 与各版本都对不上的不进待审, 影片页给说明"),
    ("PR425-parsers", "2026-12-25T20:27:39Z", "", "来源解析: 补上漏掉的字段, 修正抄错的值 (配信日与占位年份、标题截短、唱片当影片等); 存量用存着的原文重新解析"),
    ("PR425-identity-file", "2026-12-25T20:27:39Z", "", "身份: 文件片长与标题相同的来源已经证明是哪部片的不进待审; 片长不符的写清文件与各来源分钟数"),
    ("PR425-cast", "2026-12-25T20:27:39Z", "", "出演名单与共演待审收尾裁定: 官方名单完整与仅镜像站列出的结案、改名与只写名结案、官方署名查无其人换真人、演员页补人、同名按官方女优编号"),
    ("PR425-r18rec", "2026-12-25T20:27:39Z", "", "r18 镜像: 主记录空的导演 / 系列 / 厂牌从同一部片的其它商品记录补; 品番编号补到 6 位的也认得"),
    ("PR425-cast2", "2026-12-25T20:27:39Z", "", "素人百科: 演员页条目没写「出演者」的不再当整份名单; 演员页取不到时接着查片商页与系列页"),
    ("PR425-translate", "2026-12-25T20:27:39Z", "", "模型用中文拒答的句子不再当译文: 库里已写进的标题、简介、标签按没翻译重做 (缓存里的拒答不再命中); 锁定的字段不发给模型"),
    ("PR425-nagae-rental", "2026-12-25T20:27:39Z", "", "ながえ出租开始日不当实体发售日: 旧快照没存网页原文, 实体发售日取自它的片各向该站补取一次 (发售日锁定、弃置的不动)"),
    ("PR425-triage-misc", "2026-12-25T20:27:39Z", "", "身份判定排除的旧快照撤掉链接与外部编号; 兜底站取到或读到缓存但没采用的照记链接与编号 (重制版除外); 全角写坏的字符实体写库前解码"),
    ("re-cast", "2026-12-26T00:51:00Z", "", "出演名单: 官方署名像角色名、只有一个来源写了真人的, 或名单只有一个来源而两个以上独立来源一致写着另一批人的, 那些名字进共演待审"),
    ("official-legacy", "2026-12-26T00:51:00Z", "", "官网旧版式详情页 (网页存档) 按标签文字解析; 以前记成「没有」的从存着的原页补上"),
    ("wayback-snapshots", "2026-12-26T00:51:00Z", "", "存档站不只看最近一份快照 (下架后的 404 页不再盖住以前的好页), DMM 配信页无效时继续试通販页; 以前记成「没有」的重问一次"),
    ("lineage-sources", "2026-12-26T03:00:00Z", "", "来源记录: 第二层记的快照哈希在第一层找不到的, 改记该站里有这个值的那一份; 借剧照首张当的海报记上是哪个站的 (只补记录, 不改影片的值)"),
    ("weak-cast", "2026-12-26T03:00:00Z", "", "出演名单两人以上、有人只有一个独立来源支持、又没有官方名单的, 请有完整演员表的站核一次 (没问过的片各补问一次)"),
    ("duga-compare", "2026-12-26T03:00:00Z", "", "DUGA 大封面比对: 条形码处不比 (印得不一样不再算两张图), 换掉或抹掉小字的算不是同一张; 比过的片按新规则重比, 换错的换回原封面"),
    ("legacy-identity-marks", "2026-12-26T03:00:00Z", "", "没记理由的旧身份标记 (排除 / 搁置) 一律按现行规则重判: 同一部的去掉标记, 否则换成带理由的新标记"),
    ("image-redo-wait", "2026-12-26T05:44:00Z", "", "只重做图片做过、比完决定保留原图的不再记「等重做图片」: 还挂着这条的片重算结清"),
    ("plot-voided-restore", "2026-12-26T05:44:00Z", "", "打码还原改正后送翻译的文本算原文变了: 库里简介能证明是按作废的还原文本译的, 换成按现在文本译的"),
    ("identity-marks-cleared", "2026-12-26T08:00:00Z", "", "离线重算采用后的结算: 旧身份标记重判放行 (去掉标记) 的不再当成「标记没改」; 仍挂着「有差异」的片重算一次"),
    ("rerun-gaps", "2026-12-26T10:00:00Z", "", "重算没对上的几类: 素人百科存了系列页与作品表两页的重新解析时照抓取时合并; 来源重新解析后不再给的值变空照常采用; 两个独立完整演员表一致时撤下单一来源补进的人; 打码还原要问模型的随译文一起自动补算"),
    ("cast-mention-whole-name", "2026-12-26T13:00:00Z", "", "资料页条目点没点到某人按名字边界认, 短别名是别人名字的一部分时不算"),
    ("bare-host-images", "2026-12-26T14:45:00Z", "", "图片: 库里备用的剧照 / 封面 / 海报 / 预告片里只有图床根地址、没有路径的网址撤掉, 含这种网址的片重做一次图片"),
    ("film-page-date", "2026-12-26T16:00:00Z", "", "资料页同番号的条目日期与片名都对不上的按另一部片处理"),
    ("edition-cover", "2026-12-26T16:00:00Z", "", "版次与文件不同的片商官网封面 (如特典版影片的普通版大封面): 与现用封面是同一张且明显更大的换上, 来源海报比官网海报小的一并换; 有这样封面的片重做图片"),
    ("unmask-review", "2026-12-26T18:30:00Z", "", "打码还原: 与 × * 紧挨的 ● 单独判; 词表补词、长汉字词可跨两段; 单一候选但全库没见过的也问模型; 没有能填的词的 ● 按类别保留, 认不出的进审核 (涉及学段、年龄的一律保留, 「幼」不再按词表填)"),
    ("costar-own-rows", "2026-12-26T21:00:00Z", "", "共演: 资料页只认写着页面主人的行、角色标签拆开、同番号另一部片的人结案; 与主群硬冲突且标题无关的来源排除; MGS 特典版片长按普通版加特典对; 待审共演缺完整演员表来源的片补问一次"),
    ("unmask-school-restore", "2026-12-27T05:00:00Z", "", "打码还原: 涉及学段、年龄或长相的字与别的词一样按依据还原 (来源明文 → 词表唯一 → 同片证据 → 大模型 → 审核, 清单 A-33), 「幼」也按词表填; 撤回 unmask-review 里一律保留打码的那部分"),
    ("lineage-resync", "2026-12-27T08:00:00Z", "", "来源记录: 只在来源库有快照的站给的链接认得出来源了; 第二层里找不到原始快照、或链接来源不明的行重记 (只补记录, 不改影片的值)"),
    ("page-entry-films", "2026-12-27T08:00:00Z", "", "资料页补人: 页面条目日期等于某个来源写的发售日就认; 对不上或没有日期时, 时期和片商都和她其它作品对得上、又不是名单里某人换名才认; 认不得的进待审写明依据, 已在名单里的不自动撤下"),
    (
        "actor-split-films",
        "2026-12-27T08:30:00Z",
        "",
        "拆开混人的演员后, 两边名下的片按现在的条目重算署名",
    ),
    ("links-restore", "2026-12-27T10:00:00Z", "", "来源链接: 联网刮削把只在来源库有快照的站给的链接与站内编号删掉了的, 补回来"),
    ("cast-b23", "2026-12-27T21:30:00Z", "", "出演名单: 只有一个来源给的人没有冲突就采用 (没有官方名单时, 演员库里查不到也算); 与名单里某人可能是同一人的另行待审; 资料站作品表最早日期晚于本片的不算本片证据"),
    ("series-title-a21", "2026-12-27T22:00:00Z", "", "系列: 单字母系列名进待审; 第三方给的片名样系列名库里没有第二部时抓 javdb 系列页取证; 库里另一部片 (同片商 / 厂牌 / 番号前缀) 也在用就采用; 另一部片的片名带演员名等各不相同的, 不再当整句片名挡下 (清单 A-21)"),
    ("nfo-tags-unused", "2026-12-27T22:00:00Z", "", "旧 NFO 的标签一概不用 (清单 A-41), 含生成型标签和拼坏的 X·4P 拆出来的: 网上没有标签就留空, 库里取自旧 NFO 的标签撤下"),
    ("mgstage-version-a08", "2026-12-27T22:00:00Z", "", "MGSTAGE 版本 (文件时长只贴合 MGSTAGE 商品): 片名与导演先看 MGSTAGE、再片商官网, 发售日看 DMM / MGSTAGE (清单 A-08)"),
    ("cast-page-seat", "2026-12-28T20:30:00Z", "", "出演名单: 只在本人资料页一个独立来源出现、页面写的共演者之外那个位置影片各来源一致写的是别人时不添, 以前这样添上的拿下待审"),
    ("disc-before-streaming", "2026-12-29T01:30:00Z", "", "身份核对: 只有实体发售日的站比只有配信日的站早时, 日期记中性 (VDD-002 的 DVD 页不再被整份排除)"),
    ("dmm-catalog-dvd-cid", "2026-12-29T01:30:00Z", "", "DMM 检索查不到时按系列清单给的 DVD 商品编号直接开详情页"),
    ("rejudge-void-stale-marks", "2026-12-29T06:00:00Z", "", "离线重判的保险不再认已被规则改动作废的主站排除标记 (与冲突各站现在都不判为不同片)"),
    ("dmm-catalog-cover-cid", "2026-12-29T06:00:00Z", "", "系列清单封面文件夹里的 DVD 编号与商品编号不同时先开封面文件夹的"),
    ("stills-other-edition", "2026-12-29T06:00:00Z", "", "剧照: 版次与文件不同、画面也不同的组 (如 AI 重制版) 排到最后, 不再因为是官方站整套就盖过同版次的其它来源; 同一批画面的 (MGS 特典版、分割版等) 只在换过去张数不少、图不小且更好时让位; 这样的片重做图片"),
    ("cover-hd-first", "2026-12-29T06:00:00Z", "", "高清大图排同档最前; 现用的是标准 DVD 封套时, 正面不是同一幅画的高清图 (如只有封底) 不换; 首张是配信版而 DVD 封套正面不同时换回 DVD 封套; 与现用同一画面又不明显更大的不换网址; 高清候选都下载过的存量片重做图片"),
    ("cover-hd-first-download", "2026-12-29T06:00:00Z", "", "高清大图排同档最前 (接上条): 还有高清候选 (或配信版首张要比的 DVD 封套) 没下载过、要联网下载才知道换不换的存量片重做图片"),
    ("portrait-cover-rescue", "2026-12-29T18:00:00Z", "", "整部片只有竖版封面时, 补封面回合下到的大竖图留作海报 (封套仍空), 不再整份丢掉; 封套与海报都空、来源却给过封面的片重新补一次图片"),
    ("costar-given-full", "2026-12-29T18:00:00Z", "", "只写名的署名与全名名单一个名字都不共有时, 库里快照的两个独立完整演员表仍触发核对换全名"),
    ("costar-cast-notes", "2026-12-29T18:00:00Z", "", "素人百科页的共演者名单去掉「出演順」等说明, 「・」连写拆成单人, 已记下的这类待审行重判"),
    ("cast-wiki-listed-verified", "2026-12-29T19:00:00Z", "", "出演名单: 官方名单没列、演员库里认不出的人, 不再只凭素人百科只写名字的名单补入, 转待审"),
    ("cast-same-seat", "2026-12-29T19:30:00Z", "", "出演名单: 两个来源各写一个不同的名字、名单人数装不下两位时, 两人都转待审 (可能同一座位)"),
    ("cast-romaji-credit", "2026-12-29T21:00:00Z", "", "出演名单: 官方只写罗马字单名、库里认不出是谁的, 照用有页的名单, 不新建演员; 以前没结过案的单名记待审, 已结案且来源与写法没变的照旧结案"),
    ("rescue-reissue-page", "2026-12-29T22:00:00Z", "", "兜底身份核对认同片的再贩页 (【期間限定販売】等), 与聚合时同一套判据: 链接与编号照用, 发售日不取 (URFD-005 的 javdb 页以前按日期冲突丢掉)"),
    ("unmask-option-scores", "2026-12-29T22:00:00Z", "", "打码还原: 模型给每个候选打把握度; 恰好一个达到门槛 (默认 0.8) 填它, 两个以上或最高分并列进待审, 都没达到填最高的"),
    ("costar-group-notes", "2026-12-30T10:00:00Z", "", "素人百科页共演者名单去掉「N組目」前缀与「ほか計N組N名」「他N名」这类人数说明 (页面主人带前缀也认得出), 已记下的这类待审行重判"),
    ("cast-page-entry-mismatch", "2026-12-30T11:00:00Z", "", "出演名单: 只在本人资料页一个独立来源出现、页面上本片那一条点到了名单上的人却漏了影片多个来源 (或官方名单) 都写的人、又另列了影片来源和本人资料页都没有本片的人时不添, 记待审写明; 以前这样添上的拿下待审"),
    ("unmask-ask-reference", "2026-12-30T12:00:00Z", "", "打码还原 (清单 A-32): 没有来源明文时, 词表唯一 / 上下文 / 规则 / 同片证据选出的字不再直接填, 作参考交大模型判; 以前这样直接填的重新问模型"),
    ("tag-single-archive", "2026-12-30T12:10:00Z", "", "补回被删的类别: 只有一个第三方收录站给的不补、记待审 (官方来源与 r18dev 一家给了照补, 其它站要有第二个来源); 以前按单站补上的在重算时撤回"),
    ("costar-hmv-corroborate", "2026-12-30T21:00:00Z", "", "出演名单: HMV 的出演者只作佐证 (清单 A-39), 只有它列的人不进名单、记待审; 标签兜底来源各执一词时记分歧"),
    ("edition-file-conflict", "2026-12-30T23:00:00Z", "", "版次: 旧 NFO 的片长不参与; 引擎没能按文件定版次、文件片长与网上每个来源又都超出版次容差的, 记版次待审写明片长"),
    ("translate-echo", "2026-12-31T04:00:00Z", "", "模型把带假名的标题、简介原样吐回不再当译文 (多短都算): 库里这样的值按没翻译重做 (缓存与记录里的原样译文不再命中)"),
    ("angle-word-restore", "2026-12-31T09:00:00Z", "", "简介里尖括号写法的词 (「<Das>」) 不再当网页标签删掉: 译文记录里有、库里简介缺了的片重算一次补回"),
    (
        "part7a-parsers",
        "2026-12-31T12:00:00Z",
        "",
        "影片资料站解析: deeps 取出演与监督、HMV 片长、骏河屋后出商品借出演、avwiki 挂错的封面、avbase 片长、javtrailers 的 DMM 预告 (Q523 / Q532 / Q537)",
    ),
    (
        "part7a-aggregate",
        "2026-12-31T12:00:00Z",
        "",
        "取值: 网页存档 MGS 评分并入、影片库站标题的蓝光标记去掉、片商官网图名里的另一个编号 (Q516 / Q533 / Q536)",
    ),
    (
        "part7a-reparse-gaps",
        "2026-12-31T12:00:00Z",
        "",
        "重新解析补上以前不支持的九个来源和挂在旧快照上的网页 (Q521)",
    ),
    (
        "part7a-placeholder-cover",
        "2026-12-31T18:00:00Z",
        "",
        "来源把图片地址换成占位图时保留原图, 已经被换掉的换回来 (Q573)",
    ),
    ("unmask-keep-exit", "2026-12-31T19:00:00Z", "", "打码还原 (Q568, 清单 A-32): 没有可用候选的待审处 (没有任何候选、词表只给出盖不住紧挨汉字的一个候选、模型已把候选都否掉) 也交大模型, 只问是不是审查打码; 判出是专有名词、人名、地名、品牌伏字的原样保留, 是被盖住的字仍进待审"),
    ("unmask-unequal-source", "2026-12-31T19:30:00Z", "", "打码还原 (Q524, 清单 A-32): 同片别的来源在 ● 处写了字数不同的明文 (DMM「●●は、僕達の性処理ペット。」, 官网写「女子マネージャーは、…」) 不再当片商的泛指占位保留, 进审核并列出来源写法; 片商自己写的 ○○ 空位照旧保留"),
    ("unmask-pending-reask", "2026-12-31T20:00:00Z", "", "打码还原 (Q406 追加, 清单 A-32): 停在待审、没有候选也没有来源写法、模型从没看过的打码处 (如 TUE-151「女●生」、VDD-195「美人●師」) 装后交大模型重算, 问是不是审查打码; 备选词 (教師、淫汁、剛毛、陰毛, Q596) 盖得住的处同时给候选"),
    ("unmask-official-series", "2026-12-31T20:30:00Z", "", "打码还原 (Q524, 清单 A-32, 用户 12-31): 系列名被 ● 打码、同片官方站 (prestige、mgstage) 给了字数不同的明文时直接取官方写法, 不再停在审核里; 同片没有官方明文、而同一 DMM 系列号的系列目录记了 mgstage 系列名时取它 (A-32, 12-31); 两样都没有的仍按 unmask-unequal-source 进审核, ○○ 空位照旧保留"),
    ("cast-q535-stand-in", "2026-12-31T23:00:00Z", "", "出演名单: 官方署名是占位 / 只写名 / 角色名而别的站写着真人时记待审; 判只在旧 NFO 的人先拆开连写名"),
    ("film-q566-editions", "2026-12-31T23:00:00Z", "", "同号条目只差版次附注的, 取片长最接近的"),
    ("cast-q517-strangers", "2026-12-31T23:00:00Z", "", "出演名单: 名单上已有的人, 资料页条目的共演者与现名单零交集或认不出是本片时撤下记待审"),
    ("cast-q567-counter", "2026-12-31T23:00:00Z", "", "出演名单: 程序查到说得死的反证 (条目共演者对不上、位置上另有其人、年代对不上、同番号另一部片、发行早于出道) 的新人直接不补、留依据, 判成另一部片的条目带出的共演一并不补; 可能是名单里某人的、名单上原有的 (撤下记 page_unmatched_listed) 仍进待审"),
    ("sample-picture-jacket", "2027-01-01T10:00:00Z", "", "没有横版封套候选时, DMM 剧照首张是本片封套扫描图 (DVD 封套比例, 正面与竖版封面是同一幅画) 就当封套; 封套空着、缓存里有这样剧照的片重做图片"),
    ("avwikidb-source", "2027-01-01T12:00:00Z", "", "新来源 avwikidb (只在名单为空时补演员): 共演待审里缺第二来源的片点名问一次, 结果只存快照, 不当第二票"),
    ("cast-q565-mentions", "2027-01-01T18:00:00Z", "", "出演名单: 别人条目写的共演、演员库里身份核对过且没有反证的补进名单; 只有一个来源列出、署名带人物编号、没有反证的共演采用; 带链接名单里没有她不算反证"),
    ("cast-q563-reference", "2027-01-02T00:00:00Z", "", "出演名单: 只有 JavLibrary 列出的人, 演员库确认过且她别的作品独立来源也署她的按单一来源判; 名字相近且另有生日 / 站点编号证据的认作名单里那位"),
    ("duga-cover-fill", "2027-01-02T00:00:00Z", "", "封套仍空时 DUGA 横版封套补上 (正面与竖版封面是同一幅画才用); 封套空着、快照里有 DUGA 封面的片重做图片"),
    ("b0102-excluded-refs", "2027-01-02T03:00:00Z", "", "身份核对排除掉的来源不再留页面链接与站内编号 (Q316)"),
    ("b0102-release-majority", "2027-01-02T03:00:00Z", "", "实体发售日没有两个独立组支持时: DMM 页面优先, 否则取写同一天的独立组最多的 (Q409)"),
    ("b0102-title-typo", "2027-01-02T03:00:00Z", "", "片名取自片商官网而两个以上独立站点组在同一处写着同一个别的字时按多数改这一个字 (Q409)"),
    ("b0102-fresh-site-refs", "2027-01-02T03:00:00Z", "", "来源快照在库而评分、链接、站内编号没进影片的重算并进 (Q516)"),
    ("b0102-avbase-verified-stills", "2027-01-02T03:00:00Z", "", "avbase 快照按现行解析器补出核对过的剧照, 剧照一张都没下到的片补取 avbase (Q284)"),
    ("cast-q563-same-checks", "2027-01-02T04:00:00Z", "", "出演名单: 只有 JavLibrary 列出、演员库确认过的人, 与别的单一来源补入一样核疑点和片名人数并记依据, 不再直接留在名单上"),
    ("cast-hmv-javlibrary-pair", "2027-01-02T04:00:00Z", "", "出演名单: JavLibrary 加 HMV 不算两组依据 (参考站与佐证站彼此不算数), 名单上原有的这类人也按只有参考站判"),
)
# fmt: on

MOVIE_RULES_REPARSE: dict[str, tuple[str, ...]] = {
    "b0102-avbase-verified-stills": ("avbase",),
    "part7a-parsers": ("deeps", "hmv", "avbase", "surugaya", "avwiki", "javtrailers"),
    "part7a-reparse-gaps": (
        "dmm",
        "wayback_dmm",
        "javdb",
        "javlibrary",
        "javbus",
        "avbase",
        "deeps",
        "javdatabase",
        "jptt",
        "official",
        "mgstage",
        "r18dev",
        "prestige",
        "wayback_official",
        "wayback_mgstage",
        "faleno",
        "dahlia",
        "mousouzoku",
        "sougouwiki_film",
        "javstash",
    ),
    "PR425-cast2": ("sougouwiki_film",),
    "PR425-parsers": (
        "r18dev",
        "official",
        "wayback_official",
        "prestige",
        "mgstage",
        "wayback_mgstage",
        "javtrailers",
        "avwiki",
        "surugaya",
        "faleno",
        "dahlia",
        "hmv",
        "mousouzoku",
        "sougouwiki_film",
        "javstash",
    ),
    "PR425-r18rec": ("r18dev_mirror",),
    "official-legacy": ("wayback_official",),
    "rerun-gaps": ("sougouwiki_film",),
}
"""影片登记 -> 解析代码改了的来源: 自动重跑时先用存着的原文把这些来源的快照重新解析 (``sources/reparse.py``), 再重算."""

MOVIE_RULES_REFETCH: dict[str, tuple[str, ...]] = {
    "b0102-avbase-verified-stills": ("avbase",),
    "PR425-cast2": ("sougouwiki_film",),
    "PR425-nagae-rental": ("nagae",),
    "wayback-snapshots": ("wayback_official", "wayback_dmm"),
    "weak-cast": ("sougouwiki_film", "avbase", "avwiki", "minnano_film", "avwiki_perfect"),
    "series-title-a21": ("javdb",),
    "costar-own-rows": ("sougouwiki_film", "avbase", "avwiki", "minnano_film", "avwiki_perfect"),
    "dmm-catalog-dvd-cid": ("dmm",),
    "dmm-catalog-cover-cid": ("dmm",),
    "portrait-cover-rescue": ("dmm",),
    "film-q566-editions": ("javdb",),
    "avwikidb-source": ("avwikidb",),  # (fork)
}
"""影片登记 -> 重算与采用做完后联网补取一次的来源 (``handlers/facet_rule_rerun.py``): 默认只给因「没取到它的名单」进了共演待审的片各排一次,
存档站只给取到过网页却记成「没有」的片排; 列在 ``MOVIE_RULES_REFETCH_DATED`` 里的按日期挑, 列在 ``MOVIE_RULES_REFETCH_TARGETED`` 里的只取 ``handlers/rule_targets.py`` 挑中的片."""

MOVIE_RULES_REFETCH_DATED: frozenset[str] = frozenset({"PR425-nagae-rental"})
"""补取对象是实体发售日取自该站快照的片 (解析改了发售日口径、旧快照没存原文时用)."""

MOVIE_RULES_REFETCH_SERIES: frozenset[str] = frozenset({"series-title-a21"})
"""(fork) 补取对象是系列名缺第二部证据的片 (``handlers/rule_targets.series_evidence_films``): 只问给系列名的那个站, 爬虫按需抓系列页;
单字母系列名的片离线重刮一次建待审."""

MOVIE_RULES_REFETCH_WEAK: frozenset[str] = frozenset({"weak-cast"})
"""补取对象是名单支持不足、还没问过完整演员表来源的片 (``aggregate/costar_gate.weakly_supported``); 不强制重取, 两站一致就停."""

MOVIE_RULES_REFETCH_TARGETED: frozenset[str] = frozenset(
    {
        "dmm-catalog-dvd-cid",
        "dmm-catalog-cover-cid",
        "portrait-cover-rescue",
        "film-q566-editions",
        "b0102-avbase-verified-stills",
    }
)
"""(fork) 补取对象就是 ``handlers/rule_targets.py`` 为这条登记挑中的片 (``RuleChange.refetch_targeted``)."""

MOVIE_RULES_REFETCH_PENDING: frozenset[str] = frozenset({"costar-own-rows"})
"""(fork) ``MOVIE_RULES_REFETCH`` 里对象按「有待审共演、完整演员表来源没问全」挑的 (``RuleChange.refetch_pending``)."""

MOVIE_RULES_REFETCH_UNCONFIRMED: frozenset[str] = frozenset({"avwikidb-source"})
"""(fork) ``MOVIE_RULES_REFETCH`` 里对象按「有待审共演、缺第二来源」(``db/repos/rule_reruns.UNCONFIRMED_COSTAR_REASONS``) 且还没有该站快照挑的
(``RuleChange.refetch_unconfirmed``)."""

MOVIE_RULES_AFTER: dict[str, tuple[str, ...]] = {
    "PR367-weak-alias": ("PR367-actor",),
    "PR425-cast2": ("PR425-actor-costars",),  # 出演名单与补取读演员页重解析出的共演、别名
    "rerun-gaps": ("actor-page-costars",),  # 要读补取回来的演员页共演者
    "film-page-date": ("actor-film-page-date",),  # 要读演员页补上的条目日期与片名
    "costar-own-rows": ("actor-page-own-rows",),
    "actor-split-films": ("actor-split-rules",),  # 要等拆完
    "page-entry-films": ("actor-page-film-entries",),  # 要读演员页补上的条目日期与片名
    "cast-q517-strangers": ("actor-q522-sougou-add-links",),  # 要读演员页重读出的条目共演者
    "cast-q567-counter": ("actor-q522-sougou-add-links",),  # 同上
    "cast-q565-mentions": ("actor-q522-sougou-add-links",),  # 同上
    "cast-q563-reference": ("actor-q522-sougou-add-links",),  # 同上
    "cast-q563-same-checks": ("actor-q522-sougou-add-links",),  # 同上
}
"""影片登记 -> 要先重跑完的登记: 规则读演员重算的结果 (身份判定、别名), 自动重跑排在它们之后 (``handlers/facet_rule_rerun.py``)."""

MOVIE_RULES_AFFECTED_ONLY: frozenset[str] = frozenset(
    {
        "cast-page-seat",
        "actor-split-films",
        "PR425-cast2",
        "lineage-sources",
        "weak-cast",
        "duga-compare",
        "legacy-identity-marks",
        "identity-marks-cleared",
        "image-redo-wait",
        "bare-host-images",
        "film-page-date",
        "plot-voided-restore",
        "edition-cover",
        "rerun-gaps",
        "unmask-review",
        "cast-mention-whole-name",
        "costar-own-rows",
        "unmask-school-restore",
        "lineage-resync",
        "links-restore",
        "page-entry-films",
        "cast-b23",
        "series-title-a21",
        "nfo-tags-unused",
        "mgstage-version-a08",
        "disc-before-streaming",
        "dmm-catalog-dvd-cid",
        "rejudge-void-stale-marks",
        "dmm-catalog-cover-cid",
        "stills-other-edition",
        "cover-hd-first",
        "cover-hd-first-download",
        "portrait-cover-rescue",
        "sample-picture-jacket",
        "duga-cover-fill",
        "costar-given-full",
        "costar-cast-notes",
        "cast-wiki-listed-verified",
        "cast-same-seat",
        "cast-romaji-credit",
        "rescue-reissue-page",
        "unmask-option-scores",
        "costar-group-notes",
        "cast-page-entry-mismatch",
        "costar-hmv-corroborate",
        "edition-file-conflict",
        "unmask-ask-reference",
        "tag-single-archive",
        "translate-echo",
        "angle-word-restore",
        "part7a-parsers",
        "part7a-aggregate",
        "part7a-reparse-gaps",
        "part7a-placeholder-cover",
        "unmask-keep-exit",
        "unmask-unequal-source",
        "unmask-official-series",
        "unmask-pending-reask",
        "cast-q535-stand-in",
        "film-q566-editions",
        "cast-q517-strangers",
        "cast-q567-counter",
        "cast-q565-mentions",
        "cast-q563-reference",
        "avwikidb-source",
        "b0102-excluded-refs",
        "b0102-release-majority",
        "b0102-title-typo",
        "b0102-fresh-site-refs",
        "b0102-avbase-verified-stills",
        "cast-q563-same-checks",
        "cast-hmv-javlibrary-pair",
    }
)
"""只算受影响的片的影片登记 (用户 12-25 定), 各自的范围见 ``handlers/rule_targets.py``. 这一轮待跑的登记全带它才缩小, 有一条不带照旧整库.
``PR425-cast2`` 排在演员之后, 前面已经整库算过一遍, 不再整库算第二遍."""
