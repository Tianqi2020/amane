from enum import StrEnum


class NfoRetryItemKind(StrEnum):
    """审核页「重试」的条目类别."""

    FIELD = "field"
    IDENTITY = "identity"


class NfoRetryOutcome(StrEnum):
    """审核页「重试」一条的结果."""

    DECIDED = "decided"
    PENDING = "pending"
    RESCRAPE = "rescrape"
    SKIPPED = "skipped"
    FAILED = "failed"


class SiteName(StrEnum):
    """爬虫站点名称 (影片与演员源共用)."""

    TENMUSUME = "10musume"
    ONEPONDO = "1pondo"
    AIRAV = "airav"
    AURORA = "aurora"
    AV_LEAGUE = "av_league"  # (fork) AV-LEAGUE (av-league.com): 演员资料来源 (生日 / 三围 / 出身), 独立于 minnano 与 wikipedia 系的第二个生日来源
    AVBASE = "avbase"
    AVSOX = "avsox"
    AVWIKI = "avwiki"
    AVWIKI_PERFECT = "avwiki_perfect"  # (fork) AV女優パーフェクトWiki: 影片兜底 + 演员来源
    C0930 = "c0930"
    CARIBBEANCOM = "caribbeancom"
    DAHLIA = "dahlia"
    DEEPS = "deeps"
    DMM = "dmm"
    FALENO = "faleno"
    FC2 = "fc2"
    FC2CLUB = "fc2club"
    FC2PPVDB = "fc2ppvdb"
    FREEJAVBT = "freejavbt"
    GETCHU = "getchu"
    GFRIENDS = "gfriends"
    GIGA = "giga"
    GLORYQUEST = "gloryquest"
    H0930 = "h0930"
    H4610 = "h4610"
    HEYZO = "heyzo"
    HMV = "hmv"  # (fork) HMV 来源
    IQQTV = "iqqtv"
    JAV321 = "jav321"
    JAVBUS = "javbus"
    JAVDATABASE = "javdatabase"  # (fork) javdatabase 兜底来源
    JAVDB = "javdb"
    JAVLIBRARY = "javlibrary"
    JAVSTASH = "javstash"  # (fork) stash-box 来源 (JAVStash)
    JAVTEN = "javten"  # (fork) javten 只补演员的兜底来源
    JAVTRAILERS = "javtrailers"  # (fork) javtrailers 兜底来源
    JPTT = "jptt"  # (fork) JPTT 只补封面的兜底来源
    KIN8 = "kin8"
    LOCAL_NFO = "local_nfo"
    MGSTAGE = "mgstage"
    MINNANO = "minnano"
    MINNANO_FILM = "minnano_film"
    MOUSOUZOKU = "mousouzoku"
    MURAMURA = "muramura"
    NAGAE = "nagae"
    OFFICIAL = "official"
    PACOPACOMAMA = "pacopacomama"
    PRESTIGE = "prestige"
    R18DEV = "r18dev"
    SOD_SELECT = "sod_select"  # SOD select 官网 (SOD 系自营配信站): 片商官网原文, 给打码还原当证据
    SOUGOUWIKI = "sougouwiki"
    SOUGOUWIKI_FILM = "sougouwiki_film"
    STASHDB = "stashdb"  # (fork) stash-box 来源 (StashDB)
    SURUGAYA = "surugaya"  # (fork) surugaya 兜底来源
    THEPORNDB = "theporndb"
    TMDB = "tmdb"  # (fork) TMDB 官方接口, 只作演员来源 (主要补简介)
    WAAP = "waap"
    WAYBACK_DMM = "wayback_dmm"
    WAYBACK_MGSTAGE = "wayback_mgstage"  # (fork) 网页存档里的 MGS 旧详情页 (只补片长)
    WAYBACK_OFFICIAL = "wayback_official"
    WIKIDATA = "wikidata"  # (fork) Wikidata 按编号查人 (各站编号对照 / 多语言别名), 低可信只填空
    WIKIPEDIA = "wikipedia"
    XCITY = "xcity"
    XSLIST = "xslist"  # (fork) XsList (xslist.org): 演员资料来源, 经浏览器后端取页


SITES_WITHOUT_EXIT_SCOPE: tuple[SiteName, ...] = (
    SiteName.JAVDB,
    SiteName.JAVLIBRARY,
    SiteName.JAVSTASH,
    SiteName.STASHDB,
)
"""(fork) 账号站 (请求预算与停用按账号算): 只能整站一个限速, 不允许按出口各限一份. stash-box 两站按 API key 限每分钟 60 次, 分到多个出口会超."""

CLEARANCE_SITES: tuple[SiteName, ...] = (SiteName.JAVLIBRARY, SiteName.JAVTEN, SiteName.SURUGAYA, SiteName.XSLIST)
"""(fork) 要过盾的站 (爬虫声明了 ``needs_browser``, 由测试核对一致): 限速整站一个, 不按出口分、不走默认出口."""


class Language(StrEnum):
    ZH_CN = "zh_cn"
    ZH_TW = "zh_tw"
    JP = "jp"
    EN = "en"


# 浏览器渲染后端; OFF 表示不使用浏览器, 来源可经 SiteConfig.browser_backend 覆盖.
# 枚举 docstring 会进入 JSON schema 并作为前端无翻译时的兜底描述, 内部约定不要写在 docstring.
class BrowserBackendName(StrEnum):
    OFF = "off"
    PATCHRIGHT = "patchright"
    CAMOUFOX = "camoufox"
    BSK = "bsk"
    SOLVER = "solver"


# 来源的浏览器使用策略: ALWAYS 一律渲染, OFF 一律直连, AUTO 直连遇挑战后切换.
class BrowserMode(StrEnum):
    OFF = "off"
    AUTO = "auto"
    ALWAYS = "always"


# 大模型上游协议: chat = OpenAI Chat Completions, response = OpenAI Responses, anthropic = Anthropic Messages.
class ApiType(StrEnum):
    CHAT = "chat"
    RESPONSE = "response"
    ANTHROPIC = "anthropic"


class ActorGender(StrEnum):
    """演员性别 - 用于展示与按站裁剪刮削源."""

    FEMALE = "female"
    MALE = "male"
    UNKNOWN = "unknown"
    VIRTUAL = "virtual"
    """虚拟人物 (AI 生成作品的虚拟人设): 作品署名的主角, 但没有真人资料, 不去资料站补; 写进 NFO (只有男演员才被 NFO 去掉)."""


class MoveMode(StrEnum):
    """整理时将源文件写入模板路径的方式."""

    MOVE = "move"
    COPY = "copy"
    HARDLINK = "hardlink"
    SYMLINK = "symlink"


class LinkMode(StrEnum):
    """整理后在 link_template 位置如何指向真实视频."""

    STRM = "strm"
    SYMLINK = "symlink"


class LibraryAutomation(StrEnum):
    """媒体库自动化级别 (只控制发现侧). 含更低级别的行为; 自动整理由 `Library.auto_organize` 单独控制."""

    NONE = "none"
    WATCH = "watch"
    SCRAPE = "scrape"


class LibraryIngest(StrEnum):
    """媒体库文件发现通道. automation=none 时两边都不收事件."""

    NATIVE = "native"
    """操作系统文件系统事件 (watchdog Observer / 轮询)."""

    CLOUDDRIVE = "clouddrive"
    """CloudDrive file_system_watcher webhook; 不 schedule Observer."""


class LibrarySeriesKind(StrEnum):
    """库对「系列」的口径, 供 ORGANIZE 判定影片放错库."""

    NONE = "none"
    """不检查."""

    SINGLE = "single"
    """单集库: 只收单集片 (条目没有系列), 刮到系列的片按放错库处理."""

    SERIES = "series"
    """系列库: 只收系列片, 单集片按放错库处理 (``(自定义)`` 文件夹内除外)."""


class DownloadableResource(StrEnum):
    """影片附属资源类型: 刮削写入 Resource, 整理时按库配置复制到库路径."""

    thumb = "thumb"
    poster = "poster"
    extrafanart = "extrafanart"
    trailer = "trailer"


class MetadataField(StrEnum):
    TITLE = "title"
    PLOT = "plot"
    ACTORS = "actors"
    DIRECTORS = "directors"
    TAGS = "tags"
    SERIES = "series"
    RELEASE = "release"
    RUNTIME = "runtime"
    PUBLISHER = "publisher"
    STUDIO = "studio"
    POSTER_URLS = "poster_urls"
    THUMB_URLS = "thumb_urls"
    TRAILER_URLS = "trailer_urls"
    EXTRAFANART = "extrafanart"
    SCORE = "score"


class CompletenessItem(StrEnum):
    """影片信息完整度的检查项; 判定 (SQL 与 Python 两份) 在 ``db/completeness.py``."""

    TITLE = "title"
    PLOT = "plot"
    RELEASE = "release"
    RUNTIME = "runtime"
    STUDIO = "studio"
    PUBLISHER = "publisher"
    SERIES = "series"
    DIRECTORS = "directors"
    ACTORS = "actors"
    TAGS = "tags"
    RATING = "rating"
    THUMB = "thumb"
    POSTER = "poster"
    EXTRAFANART = "extrafanart"
    TRAILER = "trailer"


class ActorField(StrEnum):
    """演员人物档案的可锁字段; 除 ``ALIASES`` 外取值与 Actor 列名同形."""

    GENDER = "gender"
    BIRTHDAY = "birthday"
    BIRTHPLACE = "birthplace"
    HEIGHT = "height"
    BUST = "bust"
    WAIST = "waist"
    HIP = "hip"
    CUP = "cup"
    OVERVIEW = "overview"
    TAGLINE = "tagline"
    IMAGE_URLS = "image_urls"
    ALIASES = "aliases"
    """别名真值在 ``actor_aliases`` 行, 无对应 Actor 列."""


class WatermarkKind(StrEnum):
    """整理落盘封面角标类别. 分辨率共用 definition, 不论 4K/1080p."""

    SUBTITLE = "subtitle"
    UNCENSORED = "uncensored"
    CRACKED = "cracked"
    LEAKED = "leaked"
    DEFINITION = "definition"


class WatermarkTarget(StrEnum):
    """角标打在哪些图上 (``WatermarkConfig.targets``). fanart 与剧照从不打角标."""

    POSTER = "poster"
    THUMB = "thumb"


class NfoTagElement(StrEnum):
    """标签写入 NFO 的元素. Emby 把 ``<genre>`` 与 ``<tag>`` 分别显示为类型与标签, 两者都写会出现两份."""

    BOTH = "both"
    GENRE = "genre"
    TAG = "tag"
    NONE = "none"
    """都不写."""


class NfoTagCategory(StrEnum):
    """NFO 的 ``<genre>`` / ``<tag>`` 里可写入的标签类别; 每类各有写入位置与写法 (``NfoConfig.tags``)."""

    GENRES = "genres"
    """影片类型, 即 ``Metadata.tags``."""
    STUDIO = "studio"
    PUBLISHER = "publisher"
    DEFINITION = "definition"
    FRAME_RATE = "frame_rate"
    SUBTITLE = "subtitle"
    DISCARDED = "discarded"
    """弃置影片 (视频已移走); 与中文字幕一样没有值, 写法原样写入."""


class WatermarkCorner(StrEnum):
    """角标锚点. 同角多枚按相位顺序向内叠 (上往下 / 下往上), 右角右对齐. ``NONE`` 表示该类不加角标."""

    TOP_LEFT = "top_left"
    TOP_RIGHT = "top_right"
    BOTTOM_LEFT = "bottom_left"
    BOTTOM_RIGHT = "bottom_right"
    NONE = "none"


class TaskType(StrEnum):
    SCRAPE = "scrape"
    ORGANIZE = "organize"
    REFRESH = "refresh"
    CLEANUP = "cleanup"
    UPSCALE = "upscale"
    R18_IMPORT = "r18_import"
    ACTOR_SCRAPE = "actor_scrape"
    RESCRAPE = "rescrape"
    SCAN_INVALID = "scan_invalid"
    DELETE = "delete"
    SEMANTIC_INDEX = "semantic_index"
    SEMANTIC_BENCHMARK = "semantic_benchmark"
    ACTOR_PUSH = "actor_push"
    TEST_MODE_UNDO = "test_mode_undo"
    SERIES_REFRESH = "series_refresh"
    DISCARD = "discard"
    DISCARD_RESTORE = "discard_restore"
    FACET_DEDUP = "facet_dedup"
    NFO_FIELD_SYNC = "nfo_field_sync"
    VIDEO_INFO_BACKFILL = "video_info_backfill"
    POSTER_UPSCALE = "poster_upscale"
    TAG_TRANSLATION_REPAIR = "tag_translation_repair"
    NFO_TAG_REPAIR = "nfo_tag_repair"
    GENRE_CANONICALIZE = "genre_canonicalize"
    TAG_TRANSLATE_LEFTOVER = "tag_translate_leftover"
    ACTOR_OVERVIEW_TRANSLATE = "actor_overview_translate"
    LEGACY_CLEANUP = "legacy_cleanup"
    DISCARD_MOVIE_NFO = "discard_movie_nfo"
    DISCARD_DATA_PACK = "discard_data_pack"  # (fork) 给存量弃置片补写 .data 包
    SOURCES_BACKFILL = "sources_backfill"
    SOURCES_PAGES_CHECK = "sources_pages_check"  # (fork)
    LINEAGE_BACKFILL = "lineage_backfill"  # (fork)
    SOURCE_GAP_SCAN = "source_gap_scan"  # (fork) 「暂时找不到」盘点 (离线)
    FACET_NAMES_SYNC = "facet_names_sync"
    OUTPUTS_CHECK = "outputs_check"
    PERFORMER_FLAG_SYNC = "performer_flag_sync"  # (fork)
    PERFORMER_FLAG_RECOMPUTE = "performer_flag_recompute"  # (fork)
    JAVLIBRARY_SYNC = "javlibrary_sync"  # (fork)
    COMPILATION_SYNC = "compilation_sync"  # (fork) 合集识别: 补查收录关系并重算
    JAVLIBRARY_WANT = "javlibrary_want"  # (fork) 加入下载: 单部写 / 撤 JavLibrary「我想要」
    FORUM_SEARCH = "forum_search"  # (fork) 论坛下载: 按番号搜帖、下载附件、抽出链接
    FILE_MARKS = "file_marks"  # (fork)
    ACTOR_DUP_MERGE = "actor_dup_merge"
    REVIEW_REJUDGE = "review_rejudge"  # (fork) 冲突审核「重审」
    OUTPUTS_STALE_CHECK = "outputs_stale_check"  # (fork) NFO 过期检查 (只读清单 / 第二层 / 主库, 不读 NAS)
    RECOMPUTE = (
        "recompute"  # (fork) 离线重算: 按当前规则与来源库快照重算第二层 / 第三层, 与库里当前值比对 (只算不写主库)
    )
    NAME_LOCALIZE = "name_localize"  # (fork) 生成名称中文版 (手动 / 公认 / 字形 / 机翻), 只写中文版表
    CLOUD115_SCAN = "cloud115_scan"  # (fork) 115 网盘盘点: 只读地列出整个网盘, 写本地文件索引
    TRANSCODE_REPLACE = "transcode_replace"  # (fork) 用转好的文件换掉片库里的旧文件
    CLOUD115_APPLY = "cloud115_apply"  # (fork) 115 网盘整理: 删垃圾与相同副本到回收站、按番号归档, 或撤销一批


class GenreMappingAction(StrEnum):
    """标签写法落到 JavLibrary 类别表的处理方式."""

    MAP = "map"
    """换成类别表里某个类别的显示名."""
    ATTR = "attr"
    """属性类 (画质、字幕、促销、片商品牌等), 不算分类: 丢弃."""
    KEEP = "keep"
    """表外但确是内容分类: 换成 ``keep_name`` (同义写法共用一个)."""
    REVIEW = "review"
    """拿不准, 待人工判定: 判定前按原名保留为独立分类."""


class GenreMappingOrigin(StrEnum):
    SEED = "seed"
    RULE = "rule"
    LLM = "llm"
    MANUAL = "manual"


class UnmaskDecisionAction(StrEnum):
    """打码还原的人工判定动作 (第二层 ``unmask_decisions``)."""

    FILL = "fill"
    """这处打码填 ``fill``."""
    KEEP_MASKED = "keep_masked"
    """这处打码保留, 不还原."""
    SKIP_CATEGORY = "skip_category"
    """(标签) 这个被删的类别不补."""


FAILURE_REASON_PREFIX = "裁决请求失败："
"""请求失败 (超时、CLI 报错、内容审核拦截) 或答复无法解析时写进判定记录的理由前缀; 与「模型判定定不下」(理由是模型自己写的) 区分."""


QUOTA_COOLDOWN_FAILURE = "额度冷却中"
QUOTA_EXHAUSTED_FAILURE = "额度用尽"
BLOCKED_FAILURE_REASON = FAILURE_REASON_PREFIX + "内容审核拦截"
"""(fork) 请求被内容审核拦截的理由: 内容没变再问结果一样, 批量重裁跳过."""

QUOTA_FAILURE_REASONS: tuple[str, str] = (
    FAILURE_REASON_PREFIX + QUOTA_COOLDOWN_FAILURE,
    FAILURE_REASON_PREFIX + QUOTA_EXHAUSTED_FAILURE,
)
"""大模型裁决因额度 (冷却中 / 刚撞上限额) 失败时写进待审记录的完整理由; 冷却结束后据此挑出来重新裁决 (``handlers/cooldown_retry.py``)."""


def is_quota_failure_reason(reason: str) -> bool:
    """理由是否以额度失败开头 (理由常带 `` [...]`` 后缀, 身份审核的理由还会用换行拼接别的说明)."""
    return reason.startswith(QUOTA_FAILURE_REASONS)


def swap_quota_failure_reason(reason: str, new_reason: str) -> str:
    """把理由开头的额度失败换成 ``new_reason``, 后缀原样保留 (``reason`` 不以额度失败开头时原样返回)."""
    for prefix in QUOTA_FAILURE_REASONS:
        if reason.startswith(prefix):
            return new_reason + reason[len(prefix) :]
    return reason


LIBRARY_SITE = "库内"
"""演员字段计票里库里已有值的「站名」(见 ``aggregate/actor_identity.py::vote_fields(library=)``); 待审候选里只有它给出的取值不进指纹."""


class ForumSource(StrEnum):
    """(fork) 论坛下载抽出的链接来源 (清单里的「源」)."""

    MAGNET = "magnet"
    ED2K_115_VIDEO = "ed2k_115_video"
    """115 视频格式的 ed2k (mp4 等, 离线下载后直接可用)."""
    ED2K_115_ARCHIVE = "ed2k_115_archive"
    """115 压缩包格式的 ed2k (rar 等, 需要解压密码)."""
    FICHIER = "fichier"
    BAIDU_QR = "baidu_qr"
    """百度转存二维码图片 (值是图片相对路径, 提取码在 ``extract_code``)."""
    BAIDU_LINK = "baidu_link"
    SUBTITLE = "subtitle"
    """外挂字幕文件 (``.srt`` 等, 值是文件相对路径, 用 ``/links/{id}/file`` 取)."""


class ForumQuality(StrEnum):
    """(fork) 论坛帖子标题里标出的清晰度 (含是否 60 帧), 见 ``forum.quality.parse_quality``."""

    Q8K_60FPS = "8k_60fps"
    Q8K = "8k"
    Q4K_60FPS = "4k_60fps"
    Q4K = "4k"
    Q1440P_60FPS = "1440p_60fps"
    """1440P 或 2K."""
    Q1440P = "1440p"
    Q1080P_60FPS = "1080p_60fps"
    Q1080P = "1080p"
    Q720P_60FPS = "720p_60fps"
    Q720P = "720p"
    UNKNOWN = "unknown"
    """标题里没有清晰度标记."""


class ForumPostOrder(StrEnum):
    """(fork) 同一番号的几个帖子怎么排."""

    SUBTITLE_FIRST = "subtitle_first"
    """有外挂字幕的帖子在前, 再按清晰度 (默认)."""
    QUALITY_FIRST = "quality_first"
    """清晰度高的在前, 同清晰度有外挂字幕的在前."""


class CornerAnchor(StrEnum):
    """(fork) 「角落小窗」(过 Cloudflare 验证时临时开的小浏览器窗口) 贴主屏工作区的哪个角."""

    BOTTOM_RIGHT = "bottom_right"
    BOTTOM_LEFT = "bottom_left"
    TOP_RIGHT = "top_right"
    TOP_LEFT = "top_left"


class ForumWindowMode(StrEnum):
    """(fork) 论坛后台任务的浏览器窗口方式."""

    OFFSCREEN = "offscreen"
    """有窗口, 但放在屏幕外 (Linux 无显示时用虚拟显示)."""
    VISIBLE = "visible"
    HEADLESS = "headless"


class NameKind(StrEnum):
    """(fork) 有中文版的名字种类 (``amane.localized_names``)."""

    ACTOR = "actor"
    SERIES = "series"
    STUDIO = "studio"
    PUBLISHER = "publisher"
    TITLE = "title"


class NameNfoChoice(StrEnum):
    """(fork) NFO 里一个字段写原名还是中文版."""

    ORIGINAL = "original"
    ZH_RELIABLE = "zh_reliable"
    """有手动 / 公认 / 字形转换得来的中文版就写, 机翻的不用."""
    ZH_ANY = "zh_any"
    """有中文版就写, 含机翻."""


class NameDisplay(StrEnum):
    """(fork) 界面上名字怎么显示."""

    DUAL = "dual"
    """中文版在前、原名在后; 没有中文版或两者相同时只显示原名."""
    ZH = "zh"
    ORIGINAL = "original"
