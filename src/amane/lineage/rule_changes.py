"""规则变更登记表 (台账 Q182 ③): 改了「数据规则」的变更登记在这里, 并能数出每条规则还有多少对象没按新规则重跑过.

数据规则变了 (身份判定、字段取舍、演员核对 ...) 之后, 库里的存量要重跑对应任务才会按新规则重新生成; 登记表让
「哪些规则已经落到存量上、哪些还没有」可查, 而不是靠人记 (见 ``GET /api/lineage/rule-changes``).

**判断「某个对象按新规则处理过没有」** (取不到比对象更细的「按哪条规则」记录, 只能比时间):

- 影片: 第二层 ``identity_judgments`` 里这部片 (``metadata_id``) 最近一次判定的 ``created_at``. 每次刮削 / 窄化 / 用户点选都会
  写一条判定, 所以它就是「最后一次按规则处理」的时间; 不用 ``Metadata.updated_at`` (任何手改都会动它). (fork) 离线重算的当前结果是
  「相同」的也算处理过 (取那一行的时间, 与判定时间取晚的): 按当时的规则算出来与库里一致, 不用采用. 都没有的 (旧数据、第二层写失败)
  一律算「还没重跑」.
- 演员: 第二层不记演员, 用 ``Actor.last_scraped_at``. ``ActorScrapeHandler.handle`` 在演员刮削结束时写它 (成功、失败、抛错都写, 取消不写; 离线重算排出的演员刮削只在真处理过 (成功、没跳过、库里有 sougouwiki 以外的快照) 时才写 —— (fork, 审计 P3) 没有快照被跳过的、出错的不盖章, 免得被算成「已按新规则处理」并推迟在线补刮; 离线那一次没有联网拿新资料),
  所以它是「最近一次演员刮削结束」的时间, 不依赖任务记录 (任务记录会被清理, 清掉之后不再丢).

比较口径是 ``对象最近处理时间 < 规则生效时间`` (生效时间取合入主线的时刻). **局限**: 这是时间比较, 不是「这次处理确实用了这条规则」的记录:
(1) 只刮削了却没走到这条规则的分支, 也算已重跑 (规则的影响面不是全体对象时, 数字偏小); (2) 演员的时间戳在刮削失败时也会更新, 刮削全部失败的演员
也被算成已重跑 (数字偏小); 迁移 ``a5e18c3d7b92`` 给当时已有快照或做过演员刮削的演员补记了迁移执行当天的时间, 所以规则在此之前生效、
且之后没真正重刮的演员, 也会被算成已重跑 (数字偏小); (3) 判定记录晚于规则生效但跑的是旧进程
(开发版没重启) 时会被算成已重跑. 要精确到「用了哪条规则」, 得在判定行里记规则版本, 本期不做.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from ..db.models import TaskType
from .recompute import RESULTS as RECOMPUTE_RESULTS
from .rule_changes_facet import FACET_RULES  # (fork) 分类规则登记数据
from .rule_changes_movie import (
    MOVIE_RULES,
    MOVIE_RULES_AFFECTED_ONLY,
    MOVIE_RULES_AFTER,
    MOVIE_RULES_REFETCH,
    MOVIE_RULES_REFETCH_DATED,
    MOVIE_RULES_REFETCH_PENDING,
    MOVIE_RULES_REFETCH_SERIES,
    MOVIE_RULES_REFETCH_TARGETED,
    MOVIE_RULES_REFETCH_UNCONFIRMED,
    MOVIE_RULES_REFETCH_WEAK,
    MOVIE_RULES_REPARSE,
)  # (fork) 影片规则登记数据
from .rule_reruns import first_seen_times, rerun_rule_ids
from .store import JUDGMENTS

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .store import LineageStore

Subject = Literal["movie", "actor", "facet"]


@dataclass(frozen=True, slots=True)
class RuleChange:
    id: str
    """登记编号, 如 ``PR125``; 全表唯一."""
    title: str
    effective_at: datetime
    """规则生效时间 (UTC): 合入主线的时刻. 早于它处理过的对象是按旧规则算的."""
    commit: str
    """合入提交 (主线上的 merge 提交短哈希); 登记随规则本身一起合入时为空 (按编号找)."""
    subject: Subject
    """影响的对象: 影片 / 演员 / 分类 (系列、片商、厂牌、标签、导演; (fork) 登记在 ``rule_changes_facet.py``)."""
    rerun_task: TaskType
    """要重跑的任务类型."""
    note: str = ""
    plans: tuple[str, ...] = ()
    """(fork) 分类登记要重跑的方案 (``rule_changes_facet.PLANS``); 为空 = 已核对不重跑. 影片 / 演员登记不用."""
    after: tuple[str, ...] = ()
    """(fork, 审查第 3 轮) 要等这些登记重跑完才能排的影片登记 (登记在 ``rule_changes_movie.MOVIE_RULES_AFTER``): 自动重跑先影片后演员,
    用到演员重算结果的影片规则要在演员做完之后再重算一遍. 为空 = 不等."""
    affected_only: bool = False
    """(fork) 只影响一部分存量, 且挑得出是哪些 (``handlers/rule_targets.py`` 里有同名的一条): 这一轮待跑的登记全带它时, 自动重跑只算这些,
    不整库; 其余对象不算按旧规则处理过. 影片登记写在 ``rule_changes_movie.MOVIE_RULES_AFFECTED_ONLY``, 演员登记直接写在本条目上."""
    reparse: tuple[str, ...] = ()
    """(fork) 解析代码改了的来源: 重算前先用存着的原文重新解析. 影片登记写在 ``rule_changes_movie.MOVIE_RULES_REPARSE``,
    演员登记直接写在本条目上 (``sources/reparse_actor.py``)."""
    refetch: tuple[str, ...] = ()
    """(fork) 默认空 = 重解析缺原文也不联网 (用户: 缓存有效就不重刮).

    影片登记: 重算做完后要联网补取一次的兜底来源 (``rule_changes_movie.MOVIE_RULES_REFETCH``).
    演员登记: ``reparse`` 的站里没存原文时也要联网补抓的那几个 —— 只给「旧代码把内容解析错了、又没有原文」的站开,
    开的时候 ``note`` 写明理由和估计请求数."""
    refetch_dated: bool = False
    """(fork) 影片登记: ``refetch`` 的对象是实体发售日取自该站快照的片; 默认是因没取到该站名单进了共演待审的片."""
    refetch_series: bool = False
    """(fork) 影片登记: ``refetch`` 的对象是系列名缺第二部证据的片 (``handlers/rule_targets.series_evidence_films``)."""
    refetch_weak: bool = False
    """(fork) 影片登记: ``refetch`` 的对象是名单支持不足、没问过完整演员表来源的片 (按现行缺口条件挑)."""
    refetch_targeted: bool = False
    """(fork) 影片登记: ``refetch`` 的对象是 ``handlers/rule_targets.py`` 给这条登记挑中的片."""
    refetch_pending: bool = False
    """(fork) 影片登记: ``refetch`` 的对象是有待审共演、还有完整演员表来源没快照的片, 每部只问缺的站."""
    refetch_unconfirmed: bool = False
    """(fork) 影片登记: ``refetch`` 的对象是有缺第二来源的待审共演、还没有该站快照的片, 每部点名问."""
    refetch_truncated: tuple[str, ...] = ()
    """(fork) 演员登记: ``reparse`` 里的站没存原文时, 只给作品表被旧上限截断的演员联网补抓 (``refetch`` 是给所有人)."""


RULE_CHANGES: tuple[RuleChange, ...] = (
    RuleChange(
        id="PR125",
        title="演员身份核对",
        effective_at=datetime(2026, 12, 10, 5, 4, 35, tzinfo=UTC),
        commit="869b7b51",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR142",
        title="身份判定第二期",
        effective_at=datetime(2026, 12, 12, 0, 27, 18, tzinfo=UTC),
        commit="903e55dc",
        subject="movie",
        rerun_task=TaskType.SCRAPE,
    ),
    # (fork) 之后改演员身份 / 取值 / 改名合并规则的合入 (演员按当前规则离线重算: ``POST /actors/recompute``)
    RuleChange(
        id="PR313",
        title="演员身份第二轮 (零重合门槛、单一来源采用)",
        effective_at=datetime(2026, 12, 19, 2, 58, 25, tzinfo=UTC),
        commit="dd8d38a1",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR319",
        title="没作品演员的核查与清理口径",
        effective_at=datetime(2026, 12, 20, 0, 30, 31, tzinfo=UTC),
        commit="12ef770f",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR321",
        title="泛称署名按全名认人、演员名去年份括号",
        effective_at=datetime(2026, 12, 20, 5, 32, 26, tzinfo=UTC),
        commit="40fae85d",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR332",
        title="演员展示名按 avbase 最新原创作品署名定",
        effective_at=datetime(2026, 12, 20, 18, 17, 27, tzinfo=UTC),
        commit="cb250a33",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR343",
        title="演员资料与共演人数核对 (第十六批)",
        effective_at=datetime(2026, 12, 21, 1, 35, 36, tzinfo=UTC),
        commit="6a570334",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR351",
        title="演员审计修复 (共演名单、身份核对、撤回)",
        effective_at=datetime(2026, 12, 21, 9, 57, 58, tzinfo=UTC),
        commit="e1e30a8e",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR354-actor",
        title="名字连写拆分不切括号里的分隔符 (演员实体创建侧)",
        effective_at=datetime(2026, 12, 21, 16, 13, 21, tzinfo=UTC),
        commit="27dac8bb",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        note="PR 354 的影片侧登记在 rule_changes_movie.py; 它也影响演员实体的创建 / 别名拆分, 演员侧补登",
    ),
    RuleChange(
        id="PR366",
        title="演员性别依据与 sougouwiki 素人版作品表",
        effective_at=datetime(2026, 12, 22, 5, 10, 34, tzinfo=UTC),
        commit="bf806108",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR367-actor",
        title=(
            "演员审计修复第二轮 (生日占位统计、现艺名收敛、离线重算不盖章、官方名单冲突判不是同一人、别名清洁与混人、生日反证;"
            " 共演巧合不算作品证据、名字印证只用快照、名字规则页面的别名照写、同页认领对称、同页两人互为别名进待审、不按年龄换生日年份、"
            "维基页职业不符 / 只靠页面别名 / 同名页作品年代不符 / 作品早于出道多年的页面不采用)"
        ),
        effective_at=datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR369",
        title="演员简介取 minnano 留存页的经历; 按名字查人以生日排除同名的别人",
        effective_at=datetime(2026, 12, 22, 23, 29, 12, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        note="重跑补 minnano 的简介; 维基漏查的要联网重抓 (refresh_sites)",
    ),
    RuleChange(
        id="PR376",
        title="占位生日降精度; minnano 简介只取讲经历的区块; 生日错开一天或只差年份的一起计票; 别名去标记、拆连写",
        effective_at=datetime(2026, 12, 23, 14, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR389",
        title="同名别人的页面按年份排除; 最新艺名按影片署名先后与 avbase 并用名判定; 普通词不当别名; 变性提示不凭昵称与别名撞名",
        effective_at=datetime(2026, 12, 23, 22, 19, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR400",
        title="简介去掉现在年龄; 素人片称呼与连写的作品名不当别名; 只有名没有姓的罗马字不作同一人依据",
        effective_at=datetime(2026, 12, 24, 3, 43, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR409",
        title="生日错开一天算同一个, 罩杯跟着胸围取; 混着两个人的页面不用; 重名待审由程序定",
        effective_at=datetime(2026, 12, 24, 19, 10, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR425-text-actor",
        title="演员简介去页面样式代码; 只有年份或名字的一句话介绍不当介绍",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR425-avatar",
        title="选头像: 占位图与横图不用, 太小的排最后, javdb 头像不做水印判定, 通用名查到的 gfriends 图要有作品依据",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR425-actors",
        title="按官方女优编号拆开混了两人的条目; 同一外部编号只归一位; 英寸三围与整句出身地改正; 别名只差大小写的留一个; 生日差与作品重合",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        note="走缓存重算即可; 影片快照缺女优编号的要先重新解析影片来源",
    ),
    RuleChange(
        id="PR425-pending-actor",
        title="来源页面待审按已存数据结案 (编号链、作品表); 生日与三围冲突按规则定; 英寸三围换算",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR425-actor-costars",
        title="素人百科演员页: 记下条目里的其他出演者当出演线索 (用存着的原文重新解析; 没存原文的等缓存到期, 不联网)",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("sougouwiki",),  # 解析改了的站
    ),
    RuleChange(
        id="PR425-actor-avbase-credit",
        title="avbase 最新艺名: 被合集收录的原片算原创, 收录旧作的才算合集; 罩杯与胸围出自同一站时一起采用",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        note="署名只出现在一个番号字头上、或至少两个来源组的主名一致写另一个名字的不采用, 展示名正是这个署名时改成那个主名; "
        "资料站主名和跳转名在作品表里近期没署过或比展示名旧的不用; "
        "没存演员页原文的由 queue_page_backfill 分批补取, 取到后按新规则算",
    ),
    RuleChange(
        id="PR425-actor-translate-refusal",
        title="演员简介与一句话介绍: 模型用中文拒答的句子不当译文, 库里已写进的重做",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="PR425-actor-name-settle",
        title="演员最新艺名: 一次算到不动为止, 不再要重算两三遍才稳",
        effective_at=datetime(2026, 12, 25, 20, 27, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="re-actor-alias-only",
        title="页面只靠别名对上影片署名: 主名只被别的页面列成别名不算有来源支持, 生日对不上的按另一个人处置",
        effective_at=datetime(2026, 12, 26, 0, 51, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="re-actor-alias-junk",
        title="别名清洗: 说明、年龄、番号、混着别的文字的丢掉, 带年份的出处注记与黑话括号去掉",
        effective_at=datetime(2026, 12, 26, 0, 51, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
    ),
    RuleChange(
        id="actor-films-cap",
        title="演员页作品表放宽到 1000 条: 以前被截断的从存着的原页重新解析, 没存原页的只重新请求那一个站",
        effective_at=datetime(2026, 12, 26, 3, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("sougouwiki", "avwiki_perfect"),
        refetch_truncated=("sougouwiki", "avwiki_perfect"),
        affected_only=True,
    ),
    RuleChange(
        id="actor-films-cap-rest",
        title="作品表仍停在 200 部的素人百科演员页: actor-films-cap 漏掉的和重新解析后被整份保留的补上",
        effective_at=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("sougouwiki",),
        refetch_truncated=("sougouwiki",),
        affected_only=True,
    ),
    RuleChange(
        id="PR429-actor-shared-id",
        title="同一个外部编号两边都没作品证据时, 按编号那一站的页面认人, 结果与先算哪一位无关; 写坏的链接值不当编号",
        effective_at=datetime(2026, 12, 26, 3, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-page-costars",
        title="资料页补人要看页面写的共演者: 用得上、而快照没解析过共演者的素人百科演员页, 没存原页的重新请求一次",
        effective_at=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("sougouwiki",),
        refetch=("sougouwiki",),
        affected_only=True,
        note="旧快照没解析过作品表的共演者、也多半没存原页; 只补取用得上的演员, 约 60 次请求",
    ),
    RuleChange(
        id="actor-page-own-rows",
        title="资料页只认写着页面主人的行 (avwiki_perfect)、条目里的角色标签拆开 (素人百科)",
        effective_at=datetime(2026, 12, 26, 21, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("avwiki_perfect", "sougouwiki"),
        refetch=("avwiki_perfect", "sougouwiki"),
        affected_only=True,
        note="按页面原文重新解析; 只有没存原文的才请求, 只补取用得上的演员 (几十位)",
    ),
    RuleChange(
        id="actor-alias-page-fill",
        title="页面主名是已知别名、完整生日与核对通过的页面一致: 照用, 只填空; 维基简介开头的消歧义模板报错去掉",
        effective_at=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-namesake-body",
        title="同艺名另一个人的资料页按生日与身材排除; 单人片里别的来源写成名字极像的另一位记待审",
        effective_at=datetime(2026, 12, 26, 7, 30, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        note="没有资料快照的演员离线重算轮不到, 单人片署名的待审下次联网刮削时才提.",
    ),
    RuleChange(
        id="actor-shared-placeholder-birthday",
        title="某一站认出的占位生日 (月-日), 别的站照抄时不再算独立佐证",
        effective_at=datetime(2026, 12, 26, 13, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-film-page-date",
        title="凭资料页补进过片子的演员: 补上作品表每条的日期与片名, 用来认出番号相同的另一部片",
        effective_at=datetime(2026, 12, 26, 16, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("sougouwiki",),
        refetch=("sougouwiki",),
        affected_only=True,
        note="没存原页的重新请求一次, 约二三十次请求",
    ),
    RuleChange(
        id="actor-early-day-birthday",
        title="生日只有常早一天的站写、别的站写后一天时取后一天",
        effective_at=datetime(2026, 12, 26, 16, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-whole-measurement-set",
        title="三围逐项投票拼出哪个来源都没有的一套时, 改用来源写的整套, 罩杯跟着走",
        effective_at=datetime(2026, 12, 26, 16, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-page-id-owner",
        title="靠别的页面写着的编号认的页面, 名字与生日都对不上的不用, 这一页的编号也撤掉",
        effective_at=datetime(2026, 12, 26, 12, 30, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-namesake-merge",
        title="单人片互相署错且三个以上独立来源指向同一人的自动合并; 展示名是厂牌化名的按别站一致的主名改回",
        effective_at=datetime(2026, 12, 26, 15, 59, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-original-credit",
        title="按原创作品的先后改用现艺名",
        effective_at=datetime(2026, 12, 26, 18, 57, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        reparse=("avbase",),
    ),
    RuleChange(
        id="actor-generic-chain",
        title="Q277 通用展示名不再只凭作品表链 / 跨站作品号重合收下主名不同、零共同影片的页面",
        effective_at=datetime(2026, 12, 26, 18, 57, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-cast-miscredit",
        title="多人片里名字写错一个字建出来的演员自动并回",
        effective_at=datetime(2026, 12, 26, 19, 42, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-borrowed-name",
        title="影片侧佐证不再把库里另一位的资料页收给她, 撤掉后两人各立一页的记为不是同一人",
        effective_at=datetime(2026, 12, 26, 19, 42, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-xslist-works",
        title="xslist 演员页的作品表在身份判断里与别的站同等算数 (生日、身材的处理不变)",
        effective_at=datetime(2026, 12, 27, 8, 30, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-name-usage",
        title="现名按单人作品 (含素人, 再版和预售不算) 上各名字的使用时间定: 不重叠取最新, 重叠不改名进待审",
        effective_at=datetime(2026, 12, 27, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        reparse=("avbase",),
    ),
    RuleChange(
        id="actor-name-tagline",
        title="一句话介绍栏里只是名字或年份的旧值清掉",
        effective_at=datetime(2026, 12, 27, 17, 40, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-minnano-overview-keep",
        title="minnano 简介只去掉评论和猜测, 其余照原文保留",
        effective_at=datetime(2026, 12, 27, 21, 30, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        note="按留存的演员页原文重新取简介, 不联网; 简介变了的会重译",
    ),
    RuleChange(
        id="actor-sole-source-profile",
        title="单一来源演员资料页不是占位、没有冲突就采用; 只靠短名对上的不算, 标题零重合只进待审",
        effective_at=datetime(2026, 12, 27, 18, 10, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-split-rules",
        title="拆人规则: 单一来源不挡拆分、混页两边不用、生日不单独定案、两个来源说是同一人的不拆",
        effective_at=datetime(2026, 12, 27, 7, 30, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-dmm-id-signed",
        title="r18dev 以展示名署名的 DMM 女优编号也当身份证据",
        effective_at=datetime(2026, 12, 27, 20, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-merge-misfiled",
        title="靠错挂的片并起来的两条官方记录由程序拆回; DMM 编号不同且各有独立条目的只进待审",
        effective_at=datetime(2026, 12, 27, 22, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-decline-needs-evidence",
        title="只凭两人各立一页记的「不是同一人」撤回, 要有同片名单并列两人才记",
        effective_at=datetime(2026, 12, 27, 20, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-alias-relink",
        title="撤过的别名: 只靠它挂在名下的片重新认人",
        effective_at=datetime(2026, 12, 27, 23, 30, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-alias-scope",
        title="带适用范围的别名不单凭它认人; 只靠别名认来、本人作品表没有而另有同名的一位的片改认给那一位",
        effective_at=datetime(2026, 12, 27, 12, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-cast-evidence",
        title="影片侧佐证不算旧 NFO 与全网只写别名的片; 联系只有一处又被名单并列的名字不采信",
        effective_at=datetime(2026, 12, 27, 7, 25, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-page-film-entries",
        title="Q270 凭 javdb / avbase 资料页补进过片子的演员: 补上作品表每条的日期与片名, 用来认页面上那一条是不是本片",
        effective_at=datetime(2026, 12, 27, 8, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("javdb", "avbase"),
        refetch=("javdb", "avbase"),
        affected_only=True,
        note="没存原页的重新请求一次 (javdb 不存演员页原文), 个位数请求",
    ),
    RuleChange(
        id="actor-orphan-restore",
        title="旧口径清掉的资料齐全的演员按修改记录放回",
        effective_at=datetime(2026, 12, 28, 0, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        note="不联网、不重算; 名字现在归别的演员的不放回; 放回记在修改记录里, 可撤回",
    ),
    *(  # (fork) 影片规则登记 (``lineage/rule_changes_movie.py``)
        RuleChange(
            id=rule_id,
            title=title,
            effective_at=datetime.fromisoformat(at),
            commit=commit,
            subject="movie",
            rerun_task=TaskType.SCRAPE,
            after=MOVIE_RULES_AFTER.get(rule_id, ()),
            affected_only=rule_id in MOVIE_RULES_AFFECTED_ONLY,
            reparse=MOVIE_RULES_REPARSE.get(rule_id, ()),
            refetch=MOVIE_RULES_REFETCH.get(rule_id, ()),
            refetch_dated=rule_id in MOVIE_RULES_REFETCH_DATED,
            refetch_weak=rule_id in MOVIE_RULES_REFETCH_WEAK,
            refetch_series=rule_id in MOVIE_RULES_REFETCH_SERIES,
            refetch_pending=rule_id in MOVIE_RULES_REFETCH_PENDING,
            refetch_targeted=rule_id in MOVIE_RULES_REFETCH_TARGETED,
            refetch_unconfirmed=rule_id in MOVIE_RULES_REFETCH_UNCONFIRMED,
        )
        for rule_id, at, commit, title in MOVIE_RULES
    ),
    *(  # (fork) 分类规则登记 (``lineage/rule_changes_facet.py``)
        RuleChange(
            id=rule_id,
            title=title,
            effective_at=datetime.fromisoformat(at),
            commit=commit,
            subject="facet",
            rerun_task=TaskType.FACET_DEDUP,
            plans=plans,
        )
        for rule_id, at, commit, title, plans in FACET_RULES
    ),
    RuleChange(
        id="actor-bulk-cast-links",
        title="合集与大名单里只有名字没有演员链接的并列不算两人不是同一个的反证; 带链接的照常算",
        effective_at=datetime(2026, 12, 28, 20, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-overview-figures-only",
        title="只有名字、身高三围、日期的文字不当简介",
        effective_at=datetime(2026, 12, 28, 20, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-lone-new-year-birthday",
        title="单一来源的 1 月 1 日生日不当完整日期",
        effective_at=datetime(2026, 12, 28, 22, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-cast-candidates-no-nfo",
        title="资料页的影片名单佐证不用旧 NFO",
        effective_at=datetime(2026, 12, 28, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-birthday-low-tier-second",
        title="低档来源不算生日的第二个独立来源",
        effective_at=datetime(2026, 12, 28, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-cast-page-name-evidence",
        title="资料页主名写在本片网上出演名单里算作品佐证",
        effective_at=datetime(2026, 12, 29, 2, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-alias-shared-name",
        title="别名里有本人名、另有别名与核对通过页面相同的资料页参加计票",
        effective_at=datetime(2026, 12, 29, 9, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-claim-former-name",
        title="同一外部页别人也采用着时, 写着自己旧艺名的页面照用",
        effective_at=datetime(2026, 12, 29, 10, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-alias-shared-zero-overlap",
        title="作品与库里影片零重合的页不因别名相同参加计票",
        effective_at=datetime(2026, 12, 29, 11, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-name-link-limits",
        title="通用展示名不走名字联系",
        effective_at=datetime(2026, 12, 29, 11, 1, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-linked-cast-counter",
        title="只有名字的出演名单不算「两个人」的反证",
        effective_at=datetime(2026, 12, 29, 11, 2, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-name-doubt",
        title="现名拿不准 (像回到旧名、写法相近、改名后时间重叠) 时不改名、进待审; 原创作品按作品号认重新上架",
        effective_at=datetime(2026, 12, 29, 14, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        reparse=("avbase",),
    ),
    RuleChange(
        id="actor-id-vote",
        title="外部编号按来源组计票写回, 平票保留现值",
        effective_at=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-minnano-overview-facts",
        title="不成介绍的 minnano 文字 (宣传、标签、名字日期、身体备注、评论) 不当简介",
        effective_at=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        note="按留存的演员页原文重新取简介, 不联网",
    ),
    RuleChange(
        id="actor-adopted-page-links",
        title="来源网址只新写采用的页, 判为别人的页撤网址; gfriends 图片文件名是另一位演员的不采用; 撤回合并补改挂名单变过的片",
        effective_at=datetime(2026, 12, 29, 20, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-latin-page-backing",
        title="罗马字主名的资料页另有两条独立依据时照用",
        effective_at=datetime(2026, 12, 29, 15, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-short-name-body",
        title="零重合的短名页与多来源一致的生日年份、身高冲突时不照用",
        effective_at=datetime(2026, 12, 29, 15, 1, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-one-off-name",
        title="只署过一次的新名不顶掉还在原创上署名的现名; 身高三围来源组数打平时留库里现值; 仍有来源反对的待审不结案; 别人的旧名与截断名不收别名",
        effective_at=datetime(2026, 12, 29, 19, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-shared-page",
        title="两人同时收着的资料页不作两人分合的依据, 合并审核未结时只给页面主名对得上的一方",
        effective_at=datetime(2026, 12, 29, 15, 2, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-same-page-pair",
        title="两人手里是同一页、页上列着两人的展示名、一方采用着: 别的站各立一页也提「可能同一人」待审 (只提审, 不合并)",
        effective_at=datetime(2026, 12, 30, 1, 40, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-avatar-follows-link",
        title="已在库里的头像跟网址走: 只填空页、依据不够但网址照留的页的图留着, 判为别人或撤网址的照撤",
        effective_at=datetime(2026, 12, 30, 3, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q319-conflicts",
        title="不同来源组打平不采用编号; 生日单独一项、同一套数据的站互证不算依据; 只凭名字的页与现值矛盾的编号撤下",
        effective_at=datetime(2026, 12, 31, 1, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q522-sougou-add-links",
        title="sougouwiki 演员页: 还没有页面的人 (「?」新建链接) 也列进作品条目的出演者 (用存着的原文重读, 不联网)",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        reparse=("sougouwiki",),
    ),
    RuleChange(
        id="actor-q529-profile-fields",
        title="资料页解析: minnano 别名与タグ同名照收, DMM 女优读音收进别名",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        reparse=(
            "minnano",
            "dmm",
        ),
    ),
    RuleChange(
        id="actor-q529-fanza-check",
        title="库里女优编号从没在本人影片的官方署名里出现的: 取它的 DMM 女优页核对, 页上不是她或取不到时记待审 (不自动换号)",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        refetch=("dmm",),
        note="联网: 挑中的人没有 DMM 女优页快照的, 按库里编号另排一次只取 DMM 的演员刮削 (一位一次请求); 页上是她本人就什么都不改",
    ),
    RuleChange(
        id="actor-q538-xslist-birthday",
        title="演员生日: xslist 的生日先往后挪一天, 再和别的低可信站一样参与投票",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q527-bio",
        title="演员简介: 只有资料 (罩杯、出道日期、n/a) 的不算简介; 不成介绍的 minnano 旧文撤下",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q531-stated-dissent",
        title="简介写明生日改正、只填空来源身高差 10 厘米以上时记审核行 (不改值)",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q600-avatar-label",
        title="头像来源记号指着一张图也没留下的站: 记号跟着最后留下的图走",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q595-gender-settled",
        title="性别在同一次刮削里才定下时, 没作品佐证而没用上的站按已定的性别重核",
        effective_at=datetime(2026, 12, 31, 23, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q525-short-name",
        title="现名之后的单人作品署通用短名时提现名待审, 不再静默当没看见",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q328-stranded-page",
        title="两人同一站点编号的合并待审只要还有一页挂着就不撤回; 页面挂着而待审已撤的重刮后重新提",
        effective_at=datetime(2027, 1, 2, 0, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q587-height-majority",
        title="身高多数已定、别的来源差 10 厘米以上的进待审, 不再自动结案",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q319-conflict-release",
        title="按官方名单冲突判的不是同一人, 不因一两个作品号重合放回",
        effective_at=datetime(2027, 1, 2, 2, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q530-borrowed-image",
        title="两人别名互写而生日年份差得远时, 文件名是另一位的头像不用",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q273-held-name",
        title="现名规则定出的名字已属于另一位演员时进待审, 不再什么都不记",
        effective_at=datetime(2027, 1, 2, 2, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q320-record-text",
        title="来源结案后身份记录写结案理由",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="movie-q325-rescue-remaster",
        title="片长照片名总时数填的兜底页不按片长冲突丢弃; 重制版链接收尾时去掉",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="movie",
        rerun_task=TaskType.RECOMPUTE,
        affected_only=True,
    ),
    RuleChange(
        id="movie-q603-official-compilation",
        title="只有片商官网标了总集编、DMM 分类里没有的长片以下作品不认这个分类",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="movie",
        rerun_task=TaskType.RECOMPUTE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q526-unbacked-birthday",
        title="生日库值只有只凭名字的页面写着时, 不再算依据",
        effective_at=datetime(2027, 1, 1, 19, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q327-self-alias-dmm-page",
        title="只有本站记过的别名不再让带 DMM 女优编号的本站页只填空",
        effective_at=datetime(2027, 1, 2, 1, 30, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-b07-second-source",
        title="最新艺名: 合辑不计, 换主名要两个独立来源, 员工名排除",
        effective_at=datetime(2027, 1, 1, 20, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
    ),
    RuleChange(
        id="movie-q334-substituted-seat",
        title="混着两个人的资料页所在的站在片页上拿一位顶了另一位的位置时, 不凭这个站认",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="movie",
        rerun_task=TaskType.RECOMPUTE,
        affected_only=True,
    ),
    RuleChange(
        id="movie-q329-unasked-fallback",
        title="没发请求的兜底站快照原样冻结, 撤掉旧的「没取到」记号",
        effective_at=datetime(2027, 1, 1, 18, 0, tzinfo=UTC),
        commit="",
        subject="movie",
        rerun_task=TaskType.RECOMPUTE,
        affected_only=True,
    ),
    RuleChange(
        id="actor-q561-birthday-origin",
        title="演员重复: 名字相近的一对自动合并, 要求至少一边的生日出自站点编号一致的那些站之外",
        effective_at=datetime(2027, 1, 2, 4, 0, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        note="只收紧以后的判定: 不联网、不重算; 已经合并的不由重跑撤回",
    ),
)


def latest_rule_change(subject: Subject, changes: tuple[RuleChange, ...] = RULE_CHANGES) -> datetime | None:
    """(fork) 这类对象最近一条规则变更的生效时间; 早于它处理过的对象是按旧规则算的. 只影响一部分对象的登记 (``affected_only``) 不算."""
    return max((c.effective_at for c in changes if c.subject == subject and not c.affected_only), default=None)


def processed_before_latest_rule(
    subject: Subject, processed_at: datetime | None, changes: tuple[RuleChange, ...] = RULE_CHANGES
) -> bool:
    """(fork) 对象最近一次处理早于这类对象最新的规则变更 (没处理过也算); 库里读回的时间不带时区, 按 UTC."""
    latest = latest_rule_change(subject, changes)
    if latest is None:
        return False
    if processed_at is None:
        return True
    when = processed_at if processed_at.tzinfo else processed_at.replace(tzinfo=UTC)
    return when < latest


@dataclass(frozen=True, slots=True)
class RuleChangeStatus:
    change: RuleChange
    total: int
    """该类对象总数 (影片: 未弃置的; 演员: 全部)."""
    pending: int | None
    """还没按新规则重跑过的对象数; 取不到依据 (第二层不可用) 时为 ``None``."""


def _parse(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _last_judgment_times(store: LineageStore) -> dict[int, datetime]:
    conn = await store.connection()
    out: dict[int, datetime] = {}
    async with conn.execute(
        f"SELECT metadata_id, MAX(created_at) FROM {JUDGMENTS} WHERE metadata_id IS NOT NULL GROUP BY metadata_id"
    ) as cursor:
        for metadata_id, created in await cursor.fetchall():
            if (when := _parse(created)) is not None:
                out[int(metadata_id)] = when
    return out


async def _last_processed_times(store: LineageStore) -> dict[int, datetime]:
    """(fork) 影片最近一次「按规则处理过」的时间: 最近一次判定, 与当前重算结果为「相同」(按当时的规则算出来与库里一致) 的时间取晚的."""
    out = await _last_judgment_times(store)
    conn = await store.connection()
    async with conn.execute(
        f"SELECT metadata_id, MAX(created_at) FROM {RECOMPUTE_RESULTS} "
        "WHERE superseded_by IS NULL AND status = 'same' GROUP BY metadata_id"
    ) as cursor:
        for metadata_id, created in await cursor.fetchall():
            if (when := _parse(created)) is None:
                continue
            if (known := out.get(int(metadata_id))) is None or when > known:
                out[int(metadata_id)] = when
    return out


async def rule_change_statuses(
    repo: Repository, store: LineageStore | None, changes: tuple[RuleChange, ...] = RULE_CHANGES
) -> list[RuleChangeStatus]:
    """每条规则变更的未重跑对象数 (只读)."""
    movie_ids = await repo.live_metadata_ids() if any(c.subject == "movie" for c in changes) else []
    # (fork) 只数有资料站快照的: 没有快照的演员离线重算处理不了, 算进来「还没重跑」永远归不了零
    actor_ids = sorted(await repo.recomputable_actor_ids()) if any(c.subject == "actor" for c in changes) else []
    movie_times = await _last_processed_times(store) if store is not None and movie_ids else None
    actor_times = await repo.actor_last_scraped_times() if any(c.subject == "actor" for c in changes) else {}
    out: list[RuleChangeStatus] = []
    recorded = (
        await rerun_rule_ids(store)
        if store is not None and any(c.subject != "movie" or c.after or c.affected_only for c in changes)
        else None
    )
    seen = await first_seen_times(store) if store is not None and recorded is not None else {}
    for change in changes:
        if change.subject == "facet":  # (fork) 分类登记不按对象时间比: 只看这条登记有没有记过「已重跑」
            out.append(RuleChangeStatus(change, 1, None if recorded is None else int(change.id not in recorded)))
            continue
        if change.subject == "actor" and recorded is not None and change.id in recorded:
            # (fork) 演员已整批重跑过: 离线重算只给真处理到的演员写处理时刻, 被它跳过的与个别失败的 (列在分组参数里) 不算还没跑完
            out.append(RuleChangeStatus(change, len(actor_ids), 0))
            continue
        if change.affected_only and recorded is not None and change.id in recorded:  # (fork) 其余的片不受影响, 不用再算
            out.append(RuleChangeStatus(change, len(movie_ids), 0))
            continue
        if change.subject == "movie":
            ids, times = movie_ids, movie_times
        else:
            ids, times = actor_ids, actor_times
        if change.after and recorded is not None and change.id not in recorded:
            # (fork, 审查第 3 轮) 要等别的登记做完的: 之前的重算不算数, 没记已重跑就是全部还没跑
            out.append(RuleChangeStatus(change, len(ids), len(ids)))
            continue
        if times is None:
            out.append(RuleChangeStatus(change, len(ids), None if ids else 0))
            continue
        # (fork) 演员的自动重跑从第一次见到这条登记的时刻算起 (``rule_reruns.note_first_seen``), 这里同一口径
        since = max(change.effective_at, seen.get(change.id, change.effective_at))
        pending = sum(1 for i in ids if (t := times.get(i)) is None or t < since)
        out.append(RuleChangeStatus(change, len(ids), pending))
    return out
