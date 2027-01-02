"""演员站点结果的身份核对与多来源取值.

站点按名字查到的人可能不是库里这位 (同名异人、改名后名字被别人用). 合并前先核对, 再取值:

1. **作品重合是主证据** (``assess_film_overlap``): 页面列出的作品 (番号, 或页面不给番号时的原文标题) 与库里该演员的影片比对.
   有重合 = ``CONFIRMED``. 零重合要同时满足下面几条才是 ``FOREIGN`` (整条不用: 资料、别名、头像都不采), 否则只是无证据 ``NONE``
   (不能单独覆盖别的来源): 页面给的是番号 (只靠标题比对的站, 标题写法各异, 零重合说明不了什么);
   (fork, 用户 12-21 改口径) 不再按零重合的影片部数判: 取页面作品表里库里有**完整**官方出演者名单 (片商官网 / DMM 等; 名单人数与片名人数对上、或单体作品只列 1 人;
   官方没列全不算反证) 的影片为「可核对片」, 官方名单没有这位演员 / 页面那位、列的是库里另一位确认不是同一人的演员的片是「冲突片」;
   冲突片数占可核对片数超过 ``IdentityRules.foreign_conflict_ratio`` (默认 25%) 且不少于 ``foreign_min_conflicts`` (2) 部才判 ``FOREIGN``;
   没有可核对片、冲突不够多 (含只有 1 部冲突) 都只是无证据 ``NONE``, 按名字规则处置, **不再转待审** (旧的 ``THIN_ZERO_OVERLAP`` 不再产生).
   作品有重合 (``CONFIRMED``) 但冲突也超过比例的页面是混了别人作品的页面 (``PAGE_MIXED``), 页面主名不是展示名 / 可信别名时转 ``HELD``.
   库里早于窗口的影片不算: 改名前的作品页面本来就不会有. (fork) 窗口只数她单独出演的影片 (``FilmRefs.solo_dates``): 多人共演 / 合集片
   人工维护的作品表常漏, 漏了不说明页面是别人. 作品表与本演员别的站已核对通过的页面重合的, 也不判 ``FOREIGN`` (``_release_by_cross_site_numbers``). 页面作品是库里影片所在的那份出演名单里「页面那位」的作品时 (见 ``FilmRefs.shared_only``) 直接是 ``FOREIGN``.
   **影片侧证据** (``FilmRefs.cast_hits``): 库里这位演员的影片, 网上来源的出演名单里只剩一个对不上这位演员 / 同片别的演员的名字, 页面主名或别名对上它,
   也算作品佐证 (``CONFIRMED``), 作品表不全、库里只有几部影片时的补充; 先于零重合的 ``FOREIGN`` 判定.
   (fork) 旧 NFO 不算; 一部片要一个来源写这个名字、另一个来源写展示名才算 (全网只写这个名字是循环自证). 名字与展示名的联系
   够 ``IdentityRules.name_link_min`` 处时, 列着两个名字的页面不受这两条限制; 不够又有反证 (同一部片的名单把两人并列) 时页面不用、名字不写进别名
   (``_apply_name_links``; 主名是 X 的页面因此也改了「单凭年份差不否定有全名互证的页」的适用范围: 互证只有一处又有反证的不再照用).
2. **生日与身材只做辅助**: 改名后公称生日常常跟着改, 不用它们判人; 只在多个来源冲突时参与取值.
   (fork) 例外: 没有作品证据、名字只靠别的页面列成别名连上的页面, 生日 (月日) 与身材都对不上的是同艺名的另一个人 (``_apply_namesake_body``).
3. **多来源取值按独立来源计票** (``vote_fields``): 互相抄的站归成一组 (``INDEPENDENCE_GROUPS``), 一组只算一票
   (组内取值不一致说明不是照抄, 这一票平分给各取值); 票数相同时有作品佐证的组优先; 仍打平不挑 (不按固定优先级), 保留库内原值并交回冲突, 由调用方记待审.
4. **主名没有佐证的无证据来源** (``HELD``): 没有作品证据 (``CONFIRMED``) 时只认页面主名: 它得是库里展示名、可信的已有别名,
   或别的独立来源里「锚定」页面 (作品核对通过, 或主名本身是展示名 / 可信别名) 上列着的名字. 没锚定的页面互相报同一个主名不算佐证
   (常是按同一个搜索词搜到的同一个错人), 展示名只出现在页面别名里也不算. 不满足就整条不用 (资料、出身地、罩杯、头像、别名都不取),
   只在 ``raw`` 留快照, 由调用方记待审 (``Resolution.unvouched_sites``).
   例外: 主名是已知别名、完整生日与另一来源组核对通过的页面一致的, 采用但只填空 (``_birthday_backed_by``).
   只给标题的站点 (没有番号可比) 在窗口内库里至少 ``MIN_COUNTER_FILMS`` 部却一部都对不上时记为反证 (``Assessment.counter``):
   反证不够判 ``FOREIGN``, 只用于下面的孤立判定.
5. **名字孤立的无证据来源** (``SUSPECT``): 无证据、与别的独立来源在生日或身材上冲突, 而且页面上没有一个名字是库里展示名、
   可信的已有别名或被别的独立来源提到, 视同错人, 整条不用.

纯函数, 不读库; 库里影片由调用方整理成 ``FilmRefs``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from enum import StrEnum
from fractions import Fraction
from typing import NamedTuple, cast
from urllib.parse import urlsplit

from ..crawlers import site_roles
from ..crawlers.actor import ActorMetadata
from ..crawlers.parsing import fold_number
from ..enums import LIBRARY_SITE, SiteName
from ..parsing.alias_clean import clean_actor_aliases  # (fork)
from ..parsing.placeholder import is_placeholder
from ..utils.dates import date_precision
from ..utils.name_key import has_han_or_kana, match_key
from ..utils.name_variants import variant_matches
from .actor import AggregatedActor, merge_actor_metadata
from .actor_basis import KIND_MULTI, LEGACY_NFO_SOURCE, VOTE_FIELDS, basis_key, encode_basis, is_verified
from .actor_cup_pick import pair_cup_with_bust, pick_set_cup  # (fork)
from .actor_identity_rules import (
    DEFAULT_FEMALE_ONLY_SITES,
    MIN_TITLE_ONLY_REVIEW_FILMS,
    IdentityRules,
    SourceVerdict,
    has_real_profile,
    is_anonymous_name,
    judge_unsettled_source,
    profile_field_count,
)
from .actor_overview_pick import prefer_wiki_overview, skip_thin_minnano  # (fork)
from .actor_profile_fix import PROFILE_KEYS, sane_profile
from .birthday_precision import PlaceholderTable, lone_new_year, new_year_reduced, shift_survivors
from .birthday_slip import (  # (fork)
    SLIP_DAYS,
    agreeing_sites,
    better_day,
    days_apart,
    outnumbering_sites,
    pooled_days,
    shifted_birthday,
    slipped_placeholders,
    widest_backed,
)
from .name_keyed_pages import NAME_KEYED_SITES, misfiled_page, vouches_for_others  # (fork)
from .name_strength import is_generic_name, is_weak_name

__all__ = [
    "BIRTHDAY_NEAR_DAYS",
    "BIRTHDAY_TIER_NAMES",
    "BODY_HELD",
    "CLAIM_HELD",
    "DEFAULT_BIRTHDAY_TIERS",
    "DEFAULT_HEIGHT_GAP_CM",
    "FILL_ONLY",
    "INDEPENDENCE_GROUPS",
    "LIBRARY_SITE",
    "MIN_ALIAS_KEY_LEN",
    "MIN_COMMON_FILMS",
    "MIN_COUNTER_FILMS",
    "NUMERIC_TOLERANCE",
    "OFFICIAL_RANK_MAX",
    "PAGE_MIXED",
    "RIVAL_PAGE",
    "SINGLE_SOURCE_REVIEW_FIELDS",
    "THIN_ZERO_OVERLAP",
    "TIEBREAK_FIELDS",
    "TIERED_FIELDS",
    "VOTE_FIELDS",
    "ZERO_OVERLAP",
    "Assessment",
    "Evidence",
    "FieldVote",
    "FilmRefs",
    "LibraryValue",
    "PageClaim",
    "Resolution",
    "SiteStatus",
    "assess_film_overlap",
    "backed_birthdays",
    "body_contradiction",
    "build_film_refs",
    "cast_list_keys",
    "drop_lone_stash_box",
    "group_birthday_conflict",
    "group_birthday_holds",
    "identity_key",
    "is_other_birthday",
    "is_unnamed_page",
    "known_name_origins",
    "library_values",
    "listed_apart",
    "merge_actor_checked",
    "page_entity_names",
    "resolve_site_results",
    "source_group",
    "stored_values",
    "vote_fields",
    "witness_group",
]

MIN_ALIAS_KEY_LEN = 3
"""页面别名拿来找「页面那位」时, 比对键至少几个字符; 更短的别名 (单字、两字) 与别的演员撞名的概率太高, 除非至少两个站都提到."""

MIN_COMMON_FILMS = 1
"""页面作品与库里影片至少重合几部才算作品佐证. 一部重合就足以说明页面那位与库里这位有同一部作品 (同名异人的作品单不会与库里这位的影片重合);
单部重合也可能来自库里的错挂, 因此只当「有佐证」, 合并与改名另有更高门槛 (见 ``handlers/actor_stage_name.py``)."""

MIN_COUNTER_FILMS = 5
"""只给标题的站点, 窗口内库里至少几部影片一部都对不上才记为反证 (标题写法各异, 少量对不上不说明问题)."""

INDEPENDENCE_GROUPS: Mapping[str, str] = {
    # (fork) 抄 minnano 的站 (avwiki_perfect / sougouwiki / javdatabase 的生日与三围多半取自 minnano): 与 minnano 同一票.
    "avwiki_perfect": "minnano",
    "sougouwiki": "minnano",
    "javdatabase": "minnano",
    # avbase 的人物页带 ``meta.wikipedia`` 链接, 生日与身材很可能抄自 wikipedia: 两者一致不算两票.
    "avbase": "wikipedia",
    "wikipedia": "wikipedia",
    # (fork) wikidata 按编号取的生日等与 wikipedia 同出自维基数据条目: 不算两票.
    "wikidata": "wikipedia",
    # (fork) tmdb 的编号由维基数据条目给出, 资料也多抄自维基: 不算两票.
    "tmdb": "wikipedia",
}
"""站点 -> 来源组; 不在表里的站各自一组. 同组的站一起只算一票."""

PASSIVE_SITES: frozenset[str] = frozenset({"tmdb", "xslist"})
"""(fork) 资料被动的站 (tmdb 是志愿者编辑、多半抄自别处; xslist 是聚合站, 数据来源不明): 生日只在库里与别的站都没有时参与计票; 只凭名字对上的页面
不替别的页面作证, 不算「另有来源」. 作品表例外见 ``WORKS_WITNESS_SITES``."""

BIRTHDAY_PASSIVE_SITES: frozenset[str] = PASSIVE_SITES - {"xslist"}
"""(fork, Q538, 清单 B-14) 生日只在别处都没有时才计票的站. xslist 生日和别的低可信站一样参与投票 (先按早一天的规律往后挪, ``birthday_slip``)."""

WORKS_WITNESS_SITES: frozenset[str] = frozenset({"xslist"})
"""(fork, 用户 12-27) ``PASSIVE_SITES`` 里作品表在身份判断中与别的站同等算数的站: 页面经作品表核对通过时 (``_works_confirmed``),
照常替别的页面作证、算「另有来源」. 生日、身材等资料字段仍按 ``PASSIVE_SITES``."""

from ..config.manager import DEFAULT_BIRTHDAY_TIERS  # noqa: E402

BIRTHDAY_TIER_NAMES: tuple[str, ...] = ("official", "personal", "agency", "dmm_profile", "high", "low", "wiki")
"""生日来源的可信度档次, 由高到低 (用户 12-20 定的五档加两档聚合站): 片商官方页面 (official) > 女优本人 X / Instagram (personal) > 事务所官网 (agency) >
FANZA / DMM 女优档案 (dmm_profile) > 其余资料聚合站里的高可信 (high: minnano / AV-LEAGUE / javstash) > 低可信 (low) > Wikipedia / Wikidata (wiki).
``high`` / ``low`` 不在用户列的五档里, 保持它们原来相对「官方」与「维基」的位置 (在 DMM 档案之下、维基之上); 个人账号与事务所档目前没有爬虫, 只在表里留位置."""

OFFICIAL_RANK_MAX = BIRTHDAY_TIER_NAMES.index("dmm_profile")
"""序号不大于它的档次都算「官方档」(片商 / 本人 / 事务所 / DMM 女优档案): 只差年份时以它们为准 (``apply_year_only_rule``)."""

_LOW_RANK = BIRTHDAY_TIER_NAMES.index("low")

TIERED_FIELDS: tuple[str, ...] = ("birthday", "height")
"""先比来源档次再计票的字段 (沿用原范围): 官方档 (片商 / DMM 女优档案) 给了值就只有最高档计票. 三围仍按一站一票 (各站口径不一, 平票按资料来源顺序), 没有扩进来."""


def tier_rank(tiers: Mapping[str, str] | None, site: str) -> int:
    """站点的档次序号 (``BIRTHDAY_TIER_NAMES`` 下标, 0 最高); 不在表里按低可信 (其余聚合站, 用户 12-19)."""
    table = DEFAULT_BIRTHDAY_TIERS if tiers is None else tiers  # 仅供 ``apply_year_only_rule`` 取档次排序
    name = table.get(site) or table.get(source_group(site))
    if name is None:
        category = site_roles.birthday_category(site)  # 片商官方站 / 其网页存档按站类别归档, 不逐站点名
        name = table.get(category) if category is not None else None
    name = name or "low"
    return BIRTHDAY_TIER_NAMES.index(name) if name in BIRTHDAY_TIER_NAMES else _LOW_RANK


TIEBREAK_FIELDS: tuple[str, ...] = ("birthday", "height", "bust", "waist", "hip")
"""平票时不进待审、按资料来源顺序取优先站的值的字段. 身体数据随时间变, 各站记的是不同时期, 没有谁对谁错;
生日 (Q207 起) 同样按来源顺序取: 库里没有值时只有各站之间的平票, 顺序就是用户排的信任次序. 库内值参与的平票见 ``LIBRARY_SITE``."""

# 库内值 (``LIBRARY_SITE``, 定义在 enums) 在计票里作为独立的一组算一票 (``vote_fields(library=...)``), 排在所有来源之后.
# 库内值与别的取值平票时不按顺序让来源覆盖它: 生日只有差在 ``BIRTHDAY_NEAR_DAYS`` 天内的才让来源改 (公称生日、写法修正),
# 差得更多、又没有作品佐证就算冲突转待审; 身体数据差出容差同样算冲突.

SINGLE_SOURCE_REVIEW_FIELDS: tuple[str, ...] = ("birthday",)
"""新值只有一个独立来源、又与库里已有值差一年以上 (``BIRTHDAY_NEAR_DAYS``) 时不采用、转人工审的字段 (Q207, 用户 12-18 定)."""

BIRTHDAY_NEAR_DAYS = 365
"""生日与库内值相差不到这么多天, 算同一个人的小修正 (改日、写错月), 库内值平票时来源可以改它; 超过则转冲突待审 (Q207)."""

TIEBREAK_MAX_GAP = 5
"""同票按来源顺序取值时双方允许的最大差 (取它与 2 倍容差里小的那个: 身高 4, 三围 5); 差得更大不是四舍五入或测量时间的差别,
仍判冲突记待审, 不按顺序取."""

DEFAULT_HEIGHT_GAP_CM = 10
"""身高相差不到这么多厘米不进待审 (按来源可信度分档、同档多数、同票按资料来源顺序取); 设置 ``actor_scraping.height_review_gap_cm`` 可改."""

NUMERIC_TOLERANCE: Mapping[str, int] = {"height": 2, "bust": 3, "waist": 3, "hip": 3}
"""数值字段差在容差内算同一个值 (各站四舍五入与测量时间不同), 取先到者."""


class Evidence(StrEnum):
    CONFIRMED = "confirmed"
    NONE = "none"
    FOREIGN = "foreign"


class SiteStatus(StrEnum):
    """站点结果在合并里的处置."""

    ACCEPTED = "accepted"
    FOREIGN = "foreign"
    """作品零重合: 整条不用."""
    SUSPECT = "suspect"
    """无证据、名字孤立且与别的独立来源冲突: 整条不用."""
    UNUSED = "unused"
    """没有作品表可对照、也不是这个人唯一的信息来源 (或是占位式条目): 不用, 也不进审核 (``judge_unsettled_source``)."""
    HELD = "held"
    """没有作品证据, 页面主名也没有佐证 (展示名至多只在页面别名里): 整条不用, 只在 ``raw`` 留快照待审."""
    UNCHECKED = "unchecked"
    """因性别未知而放行查询的站, 且没有作品佐证: 无法确认是同一个人, 整条不用, 只在 ``raw`` 留快照 (``identity_unchecked``) 待审."""


def source_group(site: str) -> str:
    return INDEPENDENCE_GROUPS.get(str(site), str(site))


SAME_DATA_GROUPS: Mapping[str, str] = {
    # (fork) javstash 与 stashdb 是同一套 stash-box 数据: 实测两站给的外部编号 97.6% 相同, 编号计票已算一票, 互相不能作证.
    # 别的同源站 (抄 minnano 的几个、维基系) 已在 ``INDEPENDENCE_GROUPS``; avwiki 不是演员资料站, theporndb 是另一个库.
    "javstash": "stashbox",
    "stashdb": "stashbox",
}


def witness_group(site: str) -> str:
    """(fork) 作证用的来源组: 在 ``source_group`` 之上再把同一套数据的站并成一组 (``SAME_DATA_GROUPS``). 只用于「谁能给这一页作证」, 不改计票."""
    return SAME_DATA_GROUPS.get(str(site), source_group(site))


@dataclass(frozen=True)
class FilmRefs:
    """库里该演员出演的影片: 折叠后的番号、原文标题的比对键、发行日期 (``YYYY-MM-DD`` 前缀)."""

    numbers: frozenset[str] = frozenset()
    title_keys: frozenset[str] = frozenset()
    dates: tuple[str, ...] = ()
    shared_only: bool = False
    """有影片, 但每一部都与页面那位出现在同一个来源快照的同一份出演名单里 (两人必是不同的人), 都已排除: 按零重合判 ``FOREIGN``."""
    excluded_ids: tuple[int, ...] = ()
    """查询时当作「页面那位」排除同片影片的演员实体 id (写进判定依据)."""
    dated_titles: tuple[tuple[str, str], ...] = ()
    """``(发行日, 原文标题的比对键)``: 页面只给标题加发售日、没有番号时 (AV-LEAGUE) 按标题加日期比对."""
    dmm_ids: frozenset[str] = frozenset()
    """库里这位演员在影片署名里出现过的 DMM 女优编号 (``actor_site_ids``): 页面给了同一个编号 (``provider_ids['fanza']``) 就是作品级的硬证据."""
    solo_dates: tuple[str, ...] | None = None
    """(fork) ``dates`` 里她是唯一非男演员的影片的发行日; 零重合判 ``FOREIGN`` 时窗口只数这些 (``None`` = 调用方没给, 按 ``dates``)."""
    official_checkable: int = 0
    """(fork, 用户 12-21) 页面作品表里库里有**完整**官方出演者名单的影片数 (可核对片; 官方没列全不算反证): 名单人数与片名人数对上, 或单体作品只列 1 人."""
    official_conflicts: tuple[str, ...] = ()
    """可核对片里官方名单没有这位演员 / 页面那位、列的是库里另一位确认不是同一人的演员的影片番号 (冲突片)."""
    cast_hits: tuple[tuple[str, tuple[str, ...]], ...] = ()
    """影片侧证据: ``(名字的身份比对键, 写着这个名字的影片番号)``. 库里这位演员的影片, 网上来源 (不含旧 NFO) 的出演名单里有一个
    既不是这位演员的名字 / 别名、也不是这部片挂着的别的演员的名字 (名单里只剩它一个没对上的) —— 名单写的是另一个写法 (改名前后、异写).
    页面主名或别名对上这个名字时就是作品佐证 (``assess_film_overlap``): 站点作品表不全、库里只有几部片也能核对."""
    cast_candidates: tuple[tuple[str, tuple[str, ...]], ...] = ()
    """(fork) 不要求别的来源写展示名的影片侧名字 (含 ``cast_hits``, 同样不含旧 NFO); 资料页列着的名字「联系」够数时用."""
    cast_listed: tuple[tuple[str, tuple[str, ...]], ...] = ()
    """(fork) 本实体影片的网上名单里写着、又不是同片别的演员的名字; 只给资料页主名用 (``_apply_name_links``)."""
    together_names: frozenset[str] = frozenset()
    """(fork) 某部片的某个带演员链接的网上出演名单 (清单 B-12) 里与展示名作为两个人并列过的名字 (比对键): 反证 (``_counter_evidence``)."""
    official_names: frozenset[str] = frozenset()
    """(fork) 网上出演名单的署名「甲（乙）」里与展示名写在同一格的名字 (比对键)."""
    unproven: frozenset[str] = frozenset()
    """(fork, 用户 12-21) 页面主名不是她已证实的名字时, 库里她的影片里**不能证明身份**的 (折叠番号): 多人片, 且库里的名单把这部片归给页面那位
    (同片另一位演员叫这个名字), 或页面主名在这部片的出演名单里、却不是只有她能对上的那一格. 这些片与页面重合不算「同一人」的证据
    (单体片、名单里只有她能对上的片照算). 调用方按页面给 (``handlers/actor_scrape``)."""

    def __bool__(self) -> bool:
        return bool(self.numbers)


def build_film_refs(rows: Iterable[tuple[str, Iterable[object], str | None]]) -> FilmRefs:
    """``(番号, 各来源的原文标题, 发行日)`` -> ``FilmRefs``; 标题里非字符串的忽略."""
    numbers: set[str] = set()
    titles: set[str] = set()
    dates: list[str] = []
    dated: set[tuple[str, str]] = set()
    for number, film_titles, release in rows:
        numbers.add(fold_number(number))
        keys = [key for title in film_titles if isinstance(title, str) and title and (key := match_key(title))]
        titles.update(keys)
        if release and len(release) >= 10:
            dates.append(release[:10])
            dated.update((release[:10], key) for key in keys)
    return FilmRefs(frozenset(numbers), frozenset(titles), tuple(sorted(dates)), dated_titles=tuple(sorted(dated)))


@dataclass(frozen=True)
class FilmCast:
    """(fork, 用户 12-21) 库里她的一部多人影片的出演情况, 判这部片能不能证明页面就是她 (``unproven_films``)."""

    number: str
    """折叠番号 (``fold_number``)."""
    costars: tuple[frozenset[str], ...]
    """同片挂着的别的非男演员, 各自名字的身份比对键 (展示名、别名、她们自己的站点快照里的名字: 快照离线重算不变, 结果稳定)."""
    lists: tuple[frozenset[str], ...] = ()
    """各网上来源快照 (不含旧 NFO、过期与身份未放行的) 的出演名单, 身份比对键."""


def unproven_films(casts: Iterable[FilmCast], page_name: str, verified: Collection[str]) -> frozenset[str]:
    """(fork, 用户 12-21) 页面主名 ``page_name`` 不是她已证实的名字 (``verified``, 身份比对键) 时, 她的多人影片里不能证明页面就是她的
    (``FilmRefs.unproven``): 页面主名是同片另一位演员的名字; 或某份出演名单里有页面主名, 同时又有她已证实的名字 (页面那位是另一格),
    或去掉她已证实的名字与同片别的演员的名字后剩下不止页面主名一个 (判不出哪一格是她). 名单里没有页面主名、也对不上共演的照算.
    单体片不在 ``casts`` 里 (调用方只给多人片), 照算."""
    key = identity_key(page_name or "")
    if not key or key in verified:
        return frozenset()
    out: set[str] = set()
    for film in casts:
        if any(key in names for names in film.costars):
            out.add(film.number)
            continue
        others = frozenset().union(*film.costars)
        for listed in film.lists:
            if key not in listed:
                continue
            if listed & set(verified) or listed - others - set(verified) != {key}:
                out.add(film.number)
                break
    return frozenset(out)


_TITLE_DATE_RATIO = 0.6


def _dated_title_matches(meta: ActorMetadata, refs: FilmRefs) -> list[str]:
    """页面 ``film_dates`` (标题 -> 发售日) 与库里影片按「同一天发售 + 标题相近」对上的标题 (一边包含另一边, 或相似度 >= 0.6)."""
    if not meta.film_dates or not refs.dated_titles:
        return []
    by_date: dict[str, list[str]] = {}
    for day, key in refs.dated_titles:
        by_date.setdefault(day, []).append(key)
    out: list[str] = []
    for title, day in meta.film_dates.items():
        page_key = match_key(title)
        if not page_key:
            continue
        for key in by_date.get(day[:10], ()):
            if page_key in key or key in page_key or SequenceMatcher(None, page_key, key).ratio() >= _TITLE_DATE_RATIO:
                out.append(title)
                break
    return out


_MATCHED_SAMPLE = 20


@dataclass(frozen=True)
class NameLinks:
    """``_apply_name_links`` 的结果."""

    refs: FilmRefs | Mapping[str, FilmRefs]
    rejected: Mapping[str, str] = field(default_factory=dict)
    """不采用的页面: 站 -> 存疑的名字."""
    names: tuple[str, ...] = ()
    """存疑名字在各页面上的写法: 不写进别名."""


def _counter_evidence(key: str, refs: Sequence[FilmRefs]) -> str | None:
    """名字 ``key`` 与展示名不是同一人的反证, 没有返回 ``None``. 目前只认一种: 同一部片的网上出演名单里两个名字作为两个人并列.
    生日是编的、会随剧情改, 不作反证. 以后加别的反证写在这里."""
    if any(key in r.together_names for r in refs):
        return "同一部片的网上出演名单把它和展示名并列成两个人"
    return None


def _apply_name_links(
    present: Mapping[str, ActorMetadata],
    refs: FilmRefs | Mapping[str, FilmRefs],
    display_name: str,
    adopted: Collection[str],
    rules: IdentityRules | None = None,
) -> NameLinks:
    """(fork) 按「联系」处置页面上展示名以外的名字 X (短名与通用名不管):

    名字 X 与展示名的联系数: 同一页同时列着两个名字的独立来源组每组算 1, 影片名单里的官方署名「甲（乙）」算 1,
    影片里一个来源写 X、另一个来源写展示名算 1. 够 ``IdentityRules.name_link_min`` (设置 ``actor_scraping.identity_name_link_min``) 算联系够.
    展示名是通用名时没有名字算联系够 (反证那一条仍照原始联系数判); X 是通用名时既不算联系够、也不按反证处置.

    - 联系够: 照用; 列着 X 的页面 (列不列展示名都一样), 影片侧候选 (``FilmRefs.cast_candidates``) 也作数:
      X 是她的名字已另有依据, 不是循环自证.
    - 联系不够且有反证 (``_counter_evidence``): 主名 / 现名是 X 的页面不用, X 不写进别名、不作影片侧佐证; 主名是展示名、只在别名里
      列着 X 的页面照用. 人工确认过的页面不动. 这一条先于「单凭年份差不否定有全名互证的页」(用户 12-22).
    - 联系不够、没有反证: 不变.

    被动来源与按罗马字归页的站 (页面混着同音的别人) 的互列不算联系."""
    display = identity_key(display_name)
    if not display:
        return NameLinks(refs)
    pages = {
        site: {key: n for n in (meta.name, meta.current_name, *meta.aliases) if n and (key := identity_key(n))}
        for site, meta in present.items()
    }
    listing = {site: keys for site, keys in pages.items() if display in keys}
    by_site = {s: refs if isinstance(refs, FilmRefs) else refs.get(s, FilmRefs()) for s in present}
    every = list(by_site.values())
    names = {key: n for keys in pages.values() for key, n in keys.items() if key != display}
    need = (rules or IdentityRules()).name_link_min
    links: dict[str, int] = {}
    for key in names:
        groups = {
            source_group(site)
            for site, keys in listing.items()
            if key in keys and site not in PASSIVE_SITES and site not in NAME_KEYED_SITES
        }
        official = any(key in r.official_names for r in every)
        alternating = any(key in dict(r.cast_hits) for r in every)
        links[key] = len(groups) + official + alternating
    linked = (
        set()
        if is_generic_name(display_name)
        else {key for key, count in links.items() if count >= need and not is_generic_name(names[key])}
    )
    doubted = {
        key
        for key, count in links.items()
        if count < need
        and _long_alias(names[key])
        and not is_generic_name(names[key])
        and _counter_evidence(key, every)
    }
    if not linked and not doubted:
        return NameLinks(refs)
    out: dict[str, FilmRefs] = {}
    rejected: dict[str, str] = {}
    for site, own in by_site.items():
        hits = {k: v for k, v in own.cast_hits if k not in doubted}
        hits |= {k: v for k, v in own.cast_candidates if k in linked and k in pages.get(site, ())}
        out[site] = dataclasses.replace(own, cast_hits=tuple(sorted(hits.items())))
        meta = present[site]
        headline = {identity_key(n) for n in (meta.name, meta.current_name) if n}
        # (fork) 页面同时列着展示名, 它的主名与展示名联系够、没被并列成两个人, 又写在本片网上名单里: 这部片算本页的作品佐证
        if site in listing:
            proven = {key for key in headline & linked if not any(key in r.together_names for r in every)}
            hits |= {k: v for k, v in own.cast_listed if k in proven}
            out[site] = dataclasses.replace(own, cast_hits=tuple(sorted(hits.items())))
        if site in adopted:
            continue
        if hit := sorted(doubted & headline):
            rejected[site] = pages[site][hit[0]]
    # 用户采用的页面上列着的名字不当别人的名字撤 (与上面「人工确认过的页面不动」一致)
    vouched = {key for site, keys in pages.items() if site in adopted for key in keys}
    written = dict.fromkeys(keys[k] for keys in pages.values() for k in sorted((doubted - vouched) & keys.keys()))
    return NameLinks(out, rejected, tuple(written))


def _cast_hit_numbers(meta: ActorMetadata, refs: FilmRefs) -> tuple[str, list[str]]:
    """页面主名 / 现名 / 别名 (别名的比对键至少 ``MIN_ALIAS_KEY_LEN`` 个字符, 含汉字假名) 命中的影片侧证据: (命中的名字, 影片番号)."""
    if not refs.cast_hits:
        return "", []
    page = {
        key: name
        for name in (meta.name, meta.current_name, *meta.aliases)
        if name
        and (key := identity_key(name))
        and (name in (meta.name, meta.current_name) or _long_alias(name))
        and not is_generic_name(name)  # (fork, 用户 12-21 第 2 轮) 署名「ひな」与页面「ひな」同名不证明同一人
    }
    hits = {key: numbers for key, numbers in refs.cast_hits if key in page}
    if not hits:
        return "", []
    key = max(hits, key=lambda k: len(hits[k]))
    return page[key], sorted({fold_number(n) for numbers in hits.values() for n in numbers})


def _long_alias(name: str) -> bool:
    return has_han_or_kana(name) and len(match_key(name)) >= MIN_ALIAS_KEY_LEN


def _cast_assessment(name: str, numbers: list[str], listed: int, detail: dict[str, object]) -> Assessment:
    detail["cast_name"] = name
    detail["cast_matched_numbers"] = numbers[:_MATCHED_SAMPLE]
    return Assessment(
        Evidence.CONFIRMED,
        len(numbers),
        listed,
        f"库里 {len(numbers)} 部影片的网上出演名单写的就是页面上的名字「{name}」 (影片侧佐证)",
        detail=detail,
    )


@dataclass(frozen=True)
class Assessment:
    evidence: Evidence
    common: int = 0
    listed: int = 0
    reason: str = ""
    window: int = 0
    """页面日期窗口内库里的影片数 (页面有作品列表、零重合、窗口已知时才有值, 否则 0)."""
    counter: bool = False
    """反证: 只给标题的站点, 窗口内库里有足够多的影片却一部都对不上 (不够判 ``FOREIGN``)."""
    library_empty: bool = False
    """(fork) 页面有作品列表, 但库里这位演员没有任何影片 (没有可对照的作品): 通用名页面也可采用 (``judge_unsettled_source``)."""
    detail: Mapping[str, object] = field(default_factory=dict)
    """判定依据 (存进 ``actor_identity_records.detail``): 页面是否列全、最早日期、窗口内库里影片数、排除的实体、命中的番号与按片名对上的作品 (各前 20 个)."""


def assess_film_overlap(meta: ActorMetadata, refs: FilmRefs, rules: IdentityRules | None = None) -> Assessment:
    """页面作品与库里该演员影片的重合情况; 规则见模块说明. 零重合时按官方出演者名单冲突的比例判 ``FOREIGN`` (``rules.foreign_conflict_ratio``)."""
    numbers = {fold_number(n) for n in meta.film_numbers if n}
    titles = {key for t in meta.film_titles if t and (key := match_key(t))}
    listed = len(numbers) + len(titles)
    oldest = meta.films_oldest
    detail: dict[str, object] = {
        "films_complete": meta.films_complete,
        "films_oldest": oldest,
        "excluded_actor_ids": list(refs.excluded_ids),
    }
    cast_name, cast_numbers = _cast_hit_numbers(meta, refs)
    page_dmm = str(meta.provider_ids.get("fanza") or "").strip()
    if page_dmm and page_dmm in refs.dmm_ids:
        detail["dmm_actress_id"] = page_dmm
        return Assessment(
            Evidence.CONFIRMED,
            0,
            listed,
            f"DMM 女优编号 {page_dmm} 与库里影片署名里的编号一致 (官方编号)",
            detail=detail,
        )
    if not listed:
        if cast_numbers:
            return _cast_assessment(cast_name, cast_numbers, listed, detail)
        return Assessment(Evidence.NONE, reason="页面没有作品列表", detail=detail)
    if not refs and not refs.shared_only:
        return Assessment(Evidence.NONE, listed=listed, reason="库里该演员没有影片", library_empty=True, detail=detail)
    matched = sorted(numbers & refs.numbers)
    if refs.unproven and (coincidental := [n for n in matched if n in refs.unproven]):
        # (fork, 用户 12-21) 共演造成的巧合重合: 多人片里页面那位是另一格, 这部片不能证明页面就是她
        detail[COSTAR_OVERLAP] = coincidental[:_MATCHED_SAMPLE]
        matched = [n for n in matched if n not in refs.unproven]
    common = len(matched) + len(titles & refs.title_keys)
    dated = _dated_title_matches(meta, refs)
    if dated and not common:
        common = len(dated)
        detail["matched_titles_by_date"] = dated[:_MATCHED_SAMPLE]
    detail["matched_numbers"] = matched[:_MATCHED_SAMPLE]
    if by_title := sorted(titles & refs.title_keys):  # (fork, Q530④) 按片名对上的也写进判定记录, 否则核不了
        detail["matched_titles"] = by_title[:_MATCHED_SAMPLE]
    if common >= MIN_COMMON_FILMS:
        rules_ = rules or IdentityRules()
        checked, conflicts = refs.official_checkable, len(refs.official_conflicts)
        detail = _official_conflict_detail(refs, detail)
        if (
            checked
            and conflicts >= rules_.foreign_min_conflicts
            and conflicts / checked > rules_.foreign_conflict_ratio
        ):
            detail[PAGE_MIXED] = (
                True  # (fork, 用户 12-21) 作品有重合, 但官方名单冲突也超过比例: 页面混了别人的作品, 不翻成 FOREIGN, 按页面主名归属处置
            )
        return Assessment(Evidence.CONFIRMED, common, listed, f"作品重合 {common} 部", detail=detail)
    if cast_numbers:  # 影片侧证据: 作品表没重合 (表不全、库里只有几部), 但库里影片的网上出演名单写的就是页面上的名字
        return _cast_assessment(cast_name, cast_numbers, listed, detail)
    if refs.shared_only:
        return Assessment(
            Evidence.FOREIGN,
            0,
            listed,
            "库里的影片都与页面那位在同一份出演名单里, 不是同一人",
            detail={**detail, "shared_only": True},
        )
    if not numbers:
        window = (
            sum(1 for date in refs.dates if oldest is None or date >= oldest) if (oldest or meta.films_complete) else 0
        )
        detail["films_in_window"] = window
        if window >= MIN_COUNTER_FILMS:
            return Assessment(
                Evidence.NONE,
                0,
                listed,
                f"页面只给标题, 窗口内库里 {window} 部影片一部都对不上 (反证)",
                window=window,
                counter=True,
                detail=detail,
            )
        return Assessment(
            Evidence.NONE, 0, listed, "页面只给标题, 标题比对零重合不能判不是同一人", window=window, detail=detail
        )
    window_dates = refs.dates if refs.solo_dates is None else refs.solo_dates
    detail["films_in_window"] = sum(1 for date in window_dates if oldest is None or date >= oldest)
    # (fork, 用户 12-21) 零重合本身不算冲突, 也不再按部数门槛转待审: 按官方出演者名单冲突的比例判 (``_official_conflict_assessment``)
    return _official_conflict_assessment(refs, rules or IdentityRules(), listed, detail)


def _official_conflict_detail(refs: FilmRefs, detail: Mapping[str, object]) -> dict[str, object]:
    return {
        **detail,
        "official_checkable": refs.official_checkable,
        "official_conflicts": list(refs.official_conflicts[:_MATCHED_SAMPLE]),
        "official_conflict_count": len(refs.official_conflicts),
    }


def _official_conflict_assessment(
    refs: FilmRefs, rules: IdentityRules, listed: int, detail: Mapping[str, object]
) -> Assessment:
    """零重合页面的处置: 可核对片里冲突占比超过 ``rules.foreign_conflict_ratio`` 且冲突不少于 ``rules.foreign_min_conflicts`` 部 -> ``FOREIGN``;
    否则只是无证据 (``NONE``, 按名字规则处置): 没有可核对片, 或冲突不够多, 都不能说页面是别人."""
    checked, conflicts = refs.official_checkable, len(refs.official_conflicts)
    out = {**_official_conflict_detail(refs, detail), ZERO_OVERLAP: True}
    if checked and conflicts / checked > rules.foreign_conflict_ratio:
        if conflicts >= rules.foreign_min_conflicts:
            return Assessment(
                Evidence.FOREIGN,
                0,
                listed,
                f"页面列出 {listed} 部作品, 零重合; 库里 {checked} 部有完整官方名单的片里 {conflicts} 部官方列的是另一位演员: 不是同一人",
                detail=out,
            )
        return Assessment(
            Evidence.NONE,
            0,
            listed,
            f"页面零重合, 官方名单冲突只有 {conflicts} 部 (共 {checked} 部可核对), 样本太小, 不判不是同一人",
            detail=out,
        )
    reason = (
        f"页面零重合, 官方名单冲突 {conflicts} 部 / 可核对 {checked} 部, 未超过比例: 零重合本身不算冲突"
        if checked
        else "页面零重合, 库里没有可核对的完整官方名单: 零重合本身不算冲突"
    )
    return Assessment(Evidence.NONE, 0, listed, reason, detail=out)


@dataclass(frozen=True)
class FieldVote:
    field: str
    winner: object | None
    """取值结果; 打平 (``conflict``) 时为 ``None``."""
    conflict: bool
    candidates: Mapping[str, tuple[str, ...]]
    """取值 (``str``) -> 给出它的站点 (同一取值容差内的合并)."""
    winner_site: str | None = None
    tied: tuple[str, ...] = ()
    """票数打平时并列第一的取值 (``candidates`` 的键); 只有这些取值是「同票一方」, 其余候选 (票数更少的) 不是."""
    groups: int = 0
    """胜出取值有几个独立来源组支持 (含算票的库内值); 打平 / 冲突 / 没数时为 0. >= 2 才记「多源核对采用」(``aggregate.actor_basis``)."""
    single_source: bool = False
    """冲突的缘由: 新值只有一个来源、与库里没核对过的已有值差一年以上 (``SINGLE_SOURCE_REVIEW_FIELDS``), 保留库内值转人工审."""
    settled: str = ""
    """(fork) 非空: 原本是冲突, 按规则定了 (``aggregate/actor_conflict_settle.py``), 这是依据; 调用方记一条已结案的记录."""
    alt_years: tuple[tuple[str, tuple[str, ...]], ...] = ()
    """生日: 与胜者月日相同、只差年份的其它取值及给出它们的站点 (默认年份取档次高的来源; 另一个年份留在第二层, 标明来源)."""
    tiebreak: str = ""
    """非空表示票数打平后按规则定了胜者 (``priority``: 资料来源顺序; (fork) ``backing``: 作品核对通过的来源支持更多, 只有生日), 这时 ``conflict`` 为假、``winner`` 有值;
    调用方要记一条已结案的记录供改判."""

    whole_set: tuple[str, ...] = ()
    """(fork) 三围逐项投票拼出了哪个来源都没有的一套, 改用了某些来源写的整套 (``_settle_measurement_set``): 写这一整套的站; 罩杯在其中取."""
    kept_filled: bool = False
    """(fork) 打平时留了库里现值 (见 ``_keep_filled_ties``)."""

    @property
    def tie_reason(self) -> str:
        """(fork) 打平后怎样定的, 写进结案记录."""
        if self.tiebreak == "backing":
            return f"同档的独立来源票数相同, 取作品核对通过的来源支持更多的 {self.winner_site} 的值"
        if self.kept_filled:
            return f"独立来源票数相同, 分不出哪个错, 留库里现值 ({self.winner_site} 也这样写)"
        return f"独立来源票数相同, 按资料来源顺序取 {self.winner_site} 的值"


def _tie_limit(name: str, height_gap: int = DEFAULT_HEIGHT_GAP_CM) -> int:
    if name == "height":
        return height_gap - 1  # 差不到「进审核」门槛的身高: 同票时按来源顺序取
    return min(TIEBREAK_MAX_GAP, 2 * NUMERIC_TOLERANCE.get(name, 0))


def _tie_gap(name: str, values: list[object]) -> float:
    """同票各取值的最大差; 不是数值字段 (取不出差) 视为无穷大."""
    numbers = [v for v in values if isinstance(v, int | float)]
    return max(numbers) - min(numbers) if len(numbers) == len(values) and numbers else float("inf")


def _month_day(value: object) -> str | None:
    day = str(value)
    if date_precision(day) != "day":
        return None
    if len(day) >= 10 and day[4] == "-" and day[7] == "-":
        return day[5:10]
    return None


def apply_year_only_rule(votes: dict[str, FieldVote]) -> None:
    """生日只差年份 (月日相同) 的取值: 年份就是表决 (已先比档次) 的胜者, 另一个年份记进 ``alt_years``.

    不拿作品发行日算年龄来换年份: 生日只用来核对是不是同一个人, 不当真实信息 (用户 12-22)."""
    vote = votes.get("birthday")
    if vote is None or vote.conflict or vote.winner is None:
        return
    md = _month_day(vote.winner)
    if md is None:
        return
    alts = [(v, sites) for v, sites in vote.candidates.items() if v != str(vote.winner) and _month_day(v) == md]
    if alts:
        votes["birthday"] = dataclasses.replace(vote, alt_years=tuple(alts))


def _shift_for_vote(
    voting: Mapping[str, ActorMetadata],
    library: Mapping[str, LibraryValue] | None,
    res: Resolution,
    written: Mapping[str, str | None],
) -> tuple[dict[str, ActorMetadata], Mapping[str, LibraryValue] | None]:
    """(fork, Q538) 进生日计票的页面里, ``birthday_slip.SHIFTED_SITES`` 的完整生日换成往后挪一天的值.

    (Q538 第四轮) 挪一天只用在计票: 拿生日认人、判占位都已按页面原值 (``written``) 做完, 降过精度的 (``res.birthday_demoted``) 不挪;
    挪后成了只有它一家写的 1 月 1 日的只算到年份, 同样记进 ``res.birthday_demoted``, 库内值与它相同的一起降 (``demote_birthdays`` 同一做法).
    计票用的生日已清空的页 (弱页面) 不动."""
    out = dict(voting)
    demoted_values: dict[str, str] = {}
    for site, day in shift_survivors(written, res.birthday_demoted, source_group).items():
        meta = out.get(site)
        if meta is None or not meta.birthday or meta.birthday != written.get(site):
            continue
        out[site] = meta.model_copy(update={"birthday": day})
        if date_precision(day) != "day":
            res.birthday_demoted[site] = (meta.birthday, day)
            demoted_values[meta.birthday] = day
            demoted_values[shifted_birthday(site, meta.birthday) or meta.birthday] = day
    return out, _demoted_library(library, demoted_values) if demoted_values else library


def _settle_birthday_day(
    vote: FieldVote, order: Sequence[str], tiers: Mapping[str, str] | None, evidence: Mapping[str, Evidence]
) -> FieldVote:
    """(fork) 计票选出的生日, 后一天写的来源组更多时取后一天 (``birthday_slip.better_day``). 库内值与官方档定下的不动."""
    if vote.field != "birthday" or vote.conflict or vote.winner is None:
        return vote
    winner = str(vote.winner)
    if any(
        site == LIBRARY_SITE or tier_rank(tiers, site) <= OFFICIAL_RANK_MAX for site in vote.candidates.get(winner, ())
    ):
        return vote
    confirmed = {site for site, found in evidence.items() if found is Evidence.CONFIRMED}
    day = better_day(winner, vote.candidates, source_group, confirmed)
    if day == winner:
        return vote
    given = vote.candidates[day]
    first = LIBRARY_SITE if LIBRARY_SITE in given else min(given, key=order.index)
    groups = len({source_group(site) for site in given})
    return dataclasses.replace(vote, winner=day, winner_site=first, groups=groups, tied=(), tiebreak="")


def _cluster_index(field_name: str, reps: list[object], value: object) -> int:
    """``value`` 归入的取值簇下标 (容差内算同一个); 没有就新开一簇."""
    tolerance = NUMERIC_TOLERANCE.get(field_name, 0)
    for i, rep in enumerate(reps):
        if rep == value or (
            tolerance and isinstance(rep, int) and isinstance(value, int) and abs(rep - value) <= tolerance
        ):
            return i
    reps.append(value)
    return len(reps) - 1


def _birthday_gap_days(a: object, b: object) -> int | None:
    """两个生日相差的天数; 任一不是完整日期 (只有年份 ``1990`` 等) 读不出返回 ``None``, 调用方按「不算近」处理 (转待审)."""
    try:
        return abs((date.fromisoformat(str(a)[:10]) - date.fromisoformat(str(b)[:10])).days)
    except ValueError:
        return None


class LibraryValue(NamedTuple):
    """库里已有的一个标量值及它的来源 (``Actor.field_sources``)."""

    value: object
    origin: str


def library_values(
    current: Mapping[str, object],
    field_sources: Mapping[str, str],
    *,
    locked: Collection[str] = (),
    fields: Sequence[str] = VOTE_FIELDS,
) -> dict[str, LibraryValue]:
    """库里已有的、可以当「库内」一票的值 (字段 -> 值与来源).

    只有来源记录显示它是经过**多源核对采用**的 (采用时 >= 2 个独立来源组给出同一个值) 或**人工审定**过的 (待审里确认保留、来源记为 ``manual``),
    才算一票 (``aggregate.actor_basis``, 台账 Q207 用户 12-18 定). 不算的: 空值; 已锁定的字段 (锁定值照旧最高优先, 不参与计票);
    来自旧 NFO、只有单一来源、来源不明、没有依据记录的值 (含存量: 用缓存重算一次才会补上依据). 来源站本次又给出了这个字段的值时库内值也不算
    (它只是那个站上次的话, 不能多算一票), 这一条要看本次结果, 在 ``vote_fields`` 里按字段判."""
    out: dict[str, LibraryValue] = {}
    for name in fields:
        value = current.get(name)
        if value in (None, "") or name in locked or not is_verified(name, value, field_sources):
            continue
        out[name] = LibraryValue(value, field_sources.get(name) or "")
    return out


def stored_values(
    current: Mapping[str, object],
    field_sources: Mapping[str, str],
    *,
    locked: Collection[str] = (),
    fields: Sequence[str] = SINGLE_SOURCE_REVIEW_FIELDS,
) -> dict[str, LibraryValue]:
    """库里已有的、有真实来源 (站点或手填) 但没经过核对的值, 供 ``vote_fields(stored=)`` 做「新值只有一个来源又差一年以上转人工审」的比对.

    不含: 空值、已锁定的字段 (锁定值照旧最高优先)、来自旧 NFO 的值与来源不明的值 (用户 12-18: 整理前的旧 NFO 与本系统无关, 它们没有需要保护的,
    单一新来源照常覆盖). 多源核对或人工审定过的值已经是「库内一票」(``library_values``), 不在这里."""
    out: dict[str, LibraryValue] = {}
    for name in fields:
        value = current.get(name)
        origin = field_sources.get(name) or ""
        if value in (None, "") or name in locked or not origin or origin.split(":", 1)[0] == LEGACY_NFO_SOURCE:
            continue
        out[name] = LibraryValue(value, origin)
    return out


def _year_gap(a: object, b: object) -> int | None:
    """两个生日相差的天数, 任一方只有年份时按年数差折算 (整年算 365 天); 读不出返回 ``None``."""
    days = _birthday_gap_days(a, b)
    if days is not None:
        return days
    try:
        return abs(int(str(a)[:4]) - int(str(b)[:4])) * BIRTHDAY_NEAR_DAYS
    except ValueError:
        return None


def _top_clusters(
    score: Mapping[int, Fraction], confirmed: Mapping[int, Fraction], named: Mapping[int, Fraction] | None
) -> list[int]:
    """得分最高的取值簇 (票数, 作品佐证票数, [页面主名票数]); ``named`` 为 ``None`` 时不看页面主名."""

    def key(i: int) -> tuple[Fraction, ...]:
        return (score[i], confirmed[i]) if named is None else (score[i], confirmed[i], named[i])

    best = max(key(i) for i in score)
    return [i for i in score if key(i) == best]


def _backed_clusters(
    top: list[int],
    confirmed: Mapping[int, Fraction],
    reps: Sequence[object],
    sites_of: Mapping[int, Sequence[str]],
    evidence: Mapping[str, Evidence],
) -> list[int]:
    """(fork) 生日打平的各方 (``top``) 都只有弱页面时, 只留作品核对通过的来源组 (不分档次) 支持最多的 (``birthday_slip.widest_backed``); 有库内值的不动."""
    if len(top) < 2 or any(confirmed[i] or LIBRARY_SITE in sites_of[i] for i in top):
        return top
    checked = {
        str(reps[i]): [s for s in sites if evidence.get(s) is Evidence.CONFIRMED] for i, sites in sites_of.items()
    }
    backed = widest_backed([str(reps[i]) for i in top], checked, source_group)
    return [i for i in top if str(reps[i]) in backed]


def vote_fields(
    results: Mapping[str, ActorMetadata],
    evidence: Mapping[str, Evidence],
    *,
    order: Sequence[str],
    fields: Sequence[str] = VOTE_FIELDS,
    preferred: Collection[str] = (),
    tiebreak_fields: Collection[str] = (),
    library: Mapping[str, LibraryValue] | None = None,
    stored: Mapping[str, LibraryValue] | None = None,
    tiers: Mapping[str, str] | None = None,
    partials: bool = True,
    height_gap: int = DEFAULT_HEIGHT_GAP_CM,
) -> dict[str, FieldVote]:
    """按独立来源组计票. 只返回至少有一个来源给出值的字段.

    每个组有一票; 组内各站给出不同取值时 (说明不是照抄), 这一票平均分给这些取值.
    得票多者胜; 平票时先看有作品佐证的组 (同样的分法) 的票数, 再看页面主名就是库里展示名的站 (``preferred``) 一边的票数;
    仍平票即冲突, 不按站点顺序挑; 例外是 ``tiebreak_fields`` 里的字段: 生日 (Q207), 以及身体数据 (同票各取值相差不超过 ``TIEBREAK_MAX_GAP`` 与 2 倍容差里小的那个):
    平票时取最先出现在 ``order`` 里的站所在的取值
    (``FieldVote.tiebreak == "priority"``), 不算冲突; (fork) 生日打平的各方都只有弱页面时, 先取作品核对通过的来源组支持更多的一方 (``"backing"``),
    选出的日期再按 ``birthday_slip`` 看是不是早了一天.

    ``library`` (字段 -> 库内已有的值, 见 ``library_values``) 作为 ``LIBRARY_SITE`` 这一独立组参与, 排在所有站之后.
    库内值所在的取值胜出时 ``winner_site`` 为 ``LIBRARY_SITE`` (调用方不要覆盖, 保留库内值). 库内值卷进平票时不让来源按顺序覆盖它:
    生日只有与库内值相差不到 ``BIRTHDAY_NEAR_DAYS`` 天的取值才可按顺序取, 其余 (生日差得多、身体数据差出容差) 算冲突转待审.

    ``stored`` (字段 -> 库里已有的值, 见 ``stored_values``) 是库里没核对过的值 (不算票): 胜出的新值只有一个独立来源、又与它相差一年以上
    (``SINGLE_SOURCE_REVIEW_FIELDS``) 时不采用, 记冲突 (``FieldVote.single_source``), 保留库内值转人工审 (Q207).
    """
    votes: dict[str, FieldVote] = {}
    for name in fields:
        if name == "birthday" and partials and _has_partial_birthday(results, order, library):
            partial_vote = _vote_birthday_partial(
                results,
                evidence,
                order=order,
                preferred=preferred,
                tiebreak_fields=tiebreak_fields,
                library=(library or {}).get(name),
                stored=(stored or {}).get(name),
                tiers=tiers,
            )
            if partial_vote is not None:
                votes[name] = partial_vote
            continue
        reps: list[object] = []
        sites_of: dict[int, list[str]] = {}
        by_group: dict[str, dict[int, list[str]]] = {}
        for site in order:
            meta = results.get(site)
            value = getattr(meta, name, None) if meta is not None else None
            if value in (None, ""):
                continue
            idx = _cluster_index(name, reps, value)
            sites_of.setdefault(idx, []).append(site)
            by_group.setdefault(source_group(site), {}).setdefault(idx, []).append(site)
        lib = (library or {}).get(name)
        library_value = lib.value if lib is not None else None
        excluded_library: LibraryValue | None = None
        if library_value not in (None, "") and lib is not None and reps:
            # 来源站本次又给出了这个字段的值 (同来源组也算): 库内值只是它上次的话, 不多算一票
            own_group = source_group(lib.origin)
            if any(
                source_group(site) == own_group and getattr(results.get(site), name, None) not in (None, "")
                for site in order
            ):
                excluded_library, library_value = lib, None
        else:
            library_value = None
        if library_value is not None and reps:
            idx = _cluster_index(name, reps, library_value)
            sites_of.setdefault(idx, []).append(LIBRARY_SITE)
            by_group.setdefault(LIBRARY_SITE, {}).setdefault(idx, []).append(LIBRARY_SITE)
        if not reps:
            continue
        score = dict.fromkeys(range(len(reps)), Fraction(0))
        confirmed = dict.fromkeys(range(len(reps)), Fraction(0))
        named = dict.fromkeys(range(len(reps)), Fraction(0))
        counted = by_group
        if name in TIERED_FIELDS and tiers is not None:
            # 生日与身高三围先比档次: 只有最高一档的来源站计票 (先在每个来源组内剔除低于最高档的站, 再分票), 低档的值只留在候选里 (供「差一年以上转待审」核对).
            # 库内值 (核对过或人工审定的) 不按它记录的单个来源站定档, 不参与档次过滤, 照常计票.
            site_rank = {
                site: tier_rank(tiers, site)
                for group, touched in by_group.items()
                if group != LIBRARY_SITE
                for sites in touched.values()
                for site in sites
            }
            best = min(site_rank.values(), default=0)
            counted = {}
            for group, touched in by_group.items():
                kept_touched = {
                    i: kept
                    for i, sites in touched.items()
                    if (kept := [s for s in sites if group == LIBRARY_SITE or site_rank[s] == best])
                }
                if kept_touched:
                    counted[group] = kept_touched
        for touched in counted.values():
            share = Fraction(1, len(touched))
            for idx, sites in touched.items():
                score[idx] += share
                if any(evidence.get(s) is Evidence.CONFIRMED for s in sites):
                    confirmed[idx] += share
                if any(s in preferred for s in sites):
                    named[idx] += share
        candidates = {str(reps[i]): tuple(sites_of[i]) for i in range(len(reps))}
        if name == "birthday":  # (fork)
            pool = pooled_days([str(rep) for rep in reps], [(score[i], confirmed[i]) for i in range(len(reps))])
            score = {i: score[i] for i in pool}
        top = _top_clusters(score, confirmed, named)
        level = _top_clusters(score, confirmed, None)
        backed = _backed_clusters(level, confirmed, reps, sites_of, evidence) if name == "birthday" else level
        backing = len(backed) < len(level)
        if backing:  # (fork)
            most = max(named[i] for i in backed)
            top, counted = [i for i in backed if named[i] == most], by_group
        if library_value is not None and len(top) < len(_top_clusters(score, confirmed, None)):
            # 库内值也在平票顶上时, 页面主名不当平票依据 (它不是作品佐证, 不该让单一新来源盖过库内值)
            library_top = _top_clusters(score, confirmed, None)
            if any(LIBRARY_SITE in sites_of[i] for i in library_top):
                top = library_top
        if len(top) == 1:
            win = top[0]
            # 库内值在胜出的一簇里: 保留库内值, 沿用它原来的来源 (调用方不写)
            first = LIBRARY_SITE if LIBRARY_SITE in sites_of[win] else sites_of[win][0]
            votes[name] = FieldVote(name, reps[win], False, candidates, first)
            if backing:  # (fork)
                tied = tuple(str(reps[i]) for i in level)
                votes[name] = dataclasses.replace(votes[name], tied=tied, tiebreak="backing")
        elif name in tiebreak_fields and (
            name == "birthday" or _tie_gap(name, [reps[i] for i in top]) <= _tie_limit(name, height_gap)
        ):
            rank = {site: i for i, site in enumerate(order)}
            rank[LIBRARY_SITE] = len(order)
            pool = top
            if library_value is not None:
                lib = [i for i in top if LIBRARY_SITE in sites_of[i]]
                if lib:
                    # 库内值在平票里: 来源不按顺序覆盖它, 只有生日差得很小的取值才让来源改
                    if name == "birthday":
                        pool = [
                            i
                            for i in top
                            if i not in lib
                            and (gap := _birthday_gap_days(reps[i], library_value)) is not None
                            and gap < BIRTHDAY_NEAR_DAYS
                        ]
                    else:
                        pool = []
            if not pool:
                votes[name] = FieldVote(name, None, True, candidates)
                continue
            pick = min(pool, key=lambda i: min(rank[s] for s in sites_of[i]))
            first = min(sites_of[pick], key=lambda s: rank[s])
            votes[name] = FieldVote(
                name, reps[pick], False, candidates, first, tied=tuple(str(reps[i]) for i in top), tiebreak="priority"
            )
        else:
            votes[name] = FieldVote(name, None, True, candidates)
        votes[name] = _finish_vote(
            votes[name],
            reps,
            counted,
            stored=(stored or {}).get(name) or excluded_library,
            library_counts=library_value is not None,
            tiers=tiers,
        )
        votes[name] = _settle_birthday_day(votes[name], order, tiers, evidence)  # (fork)
    return votes


def _has_partial_birthday(
    results: Mapping[str, ActorMetadata], order: Sequence[str], library: Mapping[str, LibraryValue] | None
) -> bool:
    """有没有不完整的生日 (只有年份 / 年月: 占位日期降精度后的值) 参与表决."""
    values = [getattr(results.get(site), "birthday", None) for site in order]
    lib = (library or {}).get("birthday")
    if lib is not None:
        values.append(str(lib.value))
    return any(v not in (None, "") and date_precision(str(v)) in ("year", "month") for v in values)


def _birthday_meta(value: str) -> ActorMetadata:
    return ActorMetadata.model_validate({"name": "", "birthday": value})


def _vote_birthday_partial(
    results: Mapping[str, ActorMetadata],
    evidence: Mapping[str, Evidence],
    *,
    order: Sequence[str],
    preferred: Collection[str],
    tiebreak_fields: Collection[str],
    library: LibraryValue | None,
    stored: LibraryValue | None,
    tiers: Mapping[str, str] | None,
) -> FieldVote | None:
    """有降精度 (只有年份 / 年月) 的生日参与时的表决.

    1. **年份表决**: 每个来源的生日都只取年份, 按同一套规则 (档次、独立来源组、作品佐证、平票按来源顺序) 定出年份 ``Y``.
    2. **完整日期表决**: 只有精度为日、且年份 == ``Y`` 的取值参与 (占位日期降精度后不在其中), 规则同平时. 有结果就是最终取值 (冲突也照实记冲突).
    3. 没有可参与的完整日期: 取值只存 ``Y`` (各来源给出的年月一致且年份 == ``Y`` 时存年月), 不编月日.

    ``candidates`` 列出全部来源给出的原值 (含降精度后的与年份对不上的), 供待审与重审使用."""
    sites = [s for s in order if getattr(results.get(s), "birthday", None) not in (None, "")]
    raw: dict[str, str] = {s: str(results[s].birthday) for s in sites}
    lib_value = str(library.value) if library is not None and library.value not in (None, "") else None

    year_results = {s: _birthday_meta(f"{v[:4]}-00-00") for s, v in raw.items() if date_precision(v)}
    year_library = LibraryValue(f"{lib_value[:4]}-00-00", library.origin) if library is not None and lib_value else None
    year_vote = vote_fields(
        year_results,
        evidence,
        order=order,
        fields=["birthday"],
        preferred=preferred,
        tiebreak_fields=tiebreak_fields,
        library={"birthday": year_library} if year_library is not None else None,
        stored={"birthday": stored} if stored is not None else None,
        tiers=tiers,
        partials=False,
    ).get("birthday")
    if year_vote is None:
        return None

    candidates: dict[str, list[str]] = {}
    for s in sites:
        candidates.setdefault(raw[s], []).append(s)
    if lib_value:
        candidates.setdefault(lib_value, []).append(LIBRARY_SITE)
    all_candidates = {value: tuple(given) for value, given in candidates.items()}

    year = None if year_vote.conflict else str(year_vote.winner)[:4]
    full_results = {
        s: _birthday_meta(v) for s, v in raw.items() if date_precision(v) == "day" and (year is None or v[:4] == year)
    }
    full_library = (
        library
        if library is not None
        and lib_value is not None
        and date_precision(lib_value) == "day"
        and (year is None or lib_value[:4] == year)
        else None
    )
    if year is not None and full_results.keys() | ({LIBRARY_SITE} if full_library else set()):
        full_vote = vote_fields(
            full_results,
            evidence,
            order=order,
            fields=["birthday"],
            preferred=preferred,
            tiebreak_fields=tiebreak_fields,
            library={"birthday": full_library} if full_library is not None else None,
            stored={"birthday": stored} if stored is not None else None,
            tiers=tiers,
            partials=False,
        ).get("birthday")
        if full_vote is not None:
            return dataclasses.replace(full_vote, candidates=all_candidates)
    if year is None:
        return dataclasses.replace(year_vote, candidates=all_candidates)

    # 没有可参与的完整日期: 只存年份, 年月来源一致时存年月
    months = {
        f"{v[:7]}-00": [s for s in sites if raw[s][:7] == v[:7]]
        for v in raw.values()
        if date_precision(v) == "month" and v[:4] == year
    }
    rank = {site: i for i, site in enumerate(order)}
    winner: str = f"{year}-00-00"
    winner_site = year_vote.winner_site
    if len(months) == 1:
        winner, given = next(iter(months.items()))
        winner_site = min(given, key=lambda s: rank.get(s, 999))
    elif len(months) > 1:
        # 年月不一致: 不挑, 只存年份; 来源取支持年份的站里最先的
        supporters = [s for s in sites if raw[s][:4] == year]
        winner_site = min(supporters, key=lambda s: rank.get(s, 999)) if supporters else winner_site
    return FieldVote(
        "birthday",
        winner,
        False,
        all_candidates,
        winner_site,
        groups=year_vote.groups,
        tiebreak=year_vote.tiebreak,
    )


def second_source_tier(tiers: Mapping[str, str] | None, site: str) -> bool:
    """(fork, 清单 B-16) 这个站能不能算进「新生日值有两个独立来源」: 低可信档 (``low``) 与最低的 ``wiki`` 档不能."""
    return tiers is None or tier_rank(tiers, site) < _LOW_RANK


def _finish_vote(
    vote: FieldVote,
    reps: list[object],
    by_group: Mapping[str, Mapping[int, list[str]]],
    *,
    stored: LibraryValue | None,
    library_counts: bool,
    tiers: Mapping[str, str] | None = None,
) -> FieldVote:
    """补上胜出取值的支持组数 (``groups``); 新值只有一个来源又与库里没核对过的已有值差一年以上时改记冲突 (``single_source``)."""
    if vote.conflict or vote.winner is None:
        return vote
    idx = next((i for i, rep in enumerate(reps) if rep == vote.winner), None)
    if idx is None:
        return vote
    groups = sum(1 for touched in by_group.values() if idx in touched)
    same = {idx}
    if vote.field == "birthday":  # (fork) 错开一天的是同一个生日 (``birthday_slip``), 也算一个来源
        same |= {
            i for i, rep in enumerate(reps) if (gap := days_apart(rep, vote.winner)) is not None and gap <= SLIP_DAYS
        }
    new_groups = sum(1 for group, touched in by_group.items() if group != LIBRARY_SITE and same & touched.keys())
    strong_groups = sum(  # (fork) 低档来源不算第二个独立来源
        1
        for group, touched in by_group.items()
        if group != LIBRARY_SITE
        and any(second_source_tier(tiers, s) for i in same & touched.keys() for s in touched[i])
    )
    if (
        vote.field in SINGLE_SOURCE_REVIEW_FIELDS
        and vote.winner_site != LIBRARY_SITE
        and stored is not None
        # 库内值算票时, 它已经在表决里 (平票按差距转冲突, 其来源本次改口也不当单源); (fork) 靠低档来源凑够两组的除外
        and (not library_counts or new_groups >= 2)
        and strong_groups < 2
        and stored.value != vote.winner
        and (gap := _year_gap(vote.winner, stored.value)) is not None
        and gap >= BIRTHDAY_NEAR_DAYS
    ):
        candidates = dict(vote.candidates)
        candidates[str(stored.value)] = (*candidates.get(str(stored.value), ()), LIBRARY_SITE)
        return FieldVote(vote.field, None, True, candidates, single_source=True)
    return dataclasses.replace(vote, groups=groups)


@dataclass
class Resolution:
    """一次合并前核对的结论."""

    assessments: dict[str, Assessment] = field(default_factory=dict)
    status: dict[str, SiteStatus] = field(default_factory=dict)
    kept: dict[str, ActorMetadata] = field(default_factory=dict)
    votes: dict[str, FieldVote] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    unvouched_sites: frozenset[str] = frozenset()
    """没有作品证据、页面主名又没有佐证 (见 ``resolve_site_results``) 而整条不用 (HELD) 的站: 调用方记待审."""
    birthday_demoted: dict[str, tuple[str, str]] = field(default_factory=dict)
    """生日命中站点占位写法而降精度参与计票的站: 站点 -> (原值, 降精度后的值)."""
    female_evidence: str | None = None
    """性别未知而放行的女优站里, 作品核对通过 (``CONFIRMED``) 的第一个站: 调用方据此把性别回填为女性."""

    gender_basis: str = ""
    """``female_evidence`` 的依据说明 (写进身份记录 / 日志)."""

    strong_birth_year: int | None = None
    """(fork, 用户 12-21) 强来源定下的生日年份 (官方档, 或两个以上作品核对通过的独立来源组一致; ``_apply_birthday_contradiction``); 定不了为 ``None``."""
    borrowed_names: tuple[str, ...] = ()
    """(fork) 影片侧佐证收进来、其实属于库里另一位的页面 (``borrowed``) 独家列的名字, 与联系不够又有反证的名字 (``_apply_name_links``):
    库里的照撤."""
    predebut_names: tuple[str, ...] = ()
    """(fork, 用户 12-22) 混了别人早年作品的页面 (``_mark_predebut_pages``) 独家列的名字: 库里的照撤."""
    far_birthday_sites: frozenset[str] = frozenset()
    """(fork, 用户 12-22) 生日与更强来源差很多、但有作品或全名互证而照用的页面: 生日不参与计票."""
    disproved_held: frozenset[str] = frozenset()
    """(fork) 待审而生日与她采用的页差很多年、身高或名字也对不上的站: 是反证."""
    lacking_sites: frozenset[str] = frozenset()
    """(fork) 只因依据不够判不用的站 (``UNUSED``, 没有反证; 待审的照旧): 库里出自它们的字段值与编号不回撤."""
    fill_only_sites: frozenset[str] = frozenset()
    """(fork) 页面主名是已知别名、生日与核对通过的页面一致的站 (``_birthday_backed_by``): 采用, 只填空, 不计票."""
    far_birthday_names: frozenset[str] = frozenset()
    """(fork, 用户 12-21) 生日年份与 ``strong_birth_year`` 相差 >= ``BIRTHDAY_CONTRADICTION_YEARS`` 年的已采用页面的主名: 那是另一个人的名字, 不写进别名."""
    verified_names: tuple[str, ...] = ()
    """(fork, 用户 12-21) 她已证实的名字: 展示名、直接作品核对通过的页面主名 / 现名、影片侧佐证的署名. 这些名字的假名 / 罗马字写法不受别名拦截."""
    same_person_claims: tuple[tuple[str, PageClaim], ...] = ()
    """(fork, 用户 12-21) 同一外部页库里另一位也有快照, 页面上的名字同时列着两人的展示名: ``(站, 对方)``, 调用方记「可能同一人」待审."""
    closures: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    """(fork) 没采用的页面的结案 (``aggregate/actor_unverified.py``): 站 -> ``(resolution, 依据, 依据指纹)``."""

    @property
    def unchecked_sites(self) -> list[str]:
        return [site for site, status in self.status.items() if status is SiteStatus.UNCHECKED]

    @property
    def unused(self) -> list[str]:
        return [site for site, status in self.status.items() if status is SiteStatus.UNUSED]

    @property
    def held(self) -> list[str]:
        return [site for site, status in self.status.items() if status is SiteStatus.HELD]

    @property
    def conflicts(self) -> list[FieldVote]:
        return [vote for vote in self.votes.values() if vote.conflict]

    @property
    def tiebreaks(self) -> list[FieldVote]:
        """票数打平后按资料来源顺序定了胜者的字段 (已采用, 不进待审; 调用方记已结案的记录)."""
        return [vote for vote in self.votes.values() if vote.tiebreak]


@dataclass(frozen=True)
class PageClaim:
    """(fork) 库里另一位 (有影片的) 演员也采用着同一个外部页 (站点自己的人物编号相同, 见 ``aggregate/page_claims.py``)."""

    actor_id: int
    name: str
    confirmed: bool
    """她对这一页有作品证据 (身份记录 ``evidence=confirmed``)."""
    blocks: bool = False
    """两人的合并审核未结, 页面主名是她的名字、不是本演员的 (``actor_borrowed_name.blocked_by_rival``)."""
    profile_match: bool = False
    """(fork) 页面资料与她逐项吻合 (``handlers/actor_scrape._same_profile``)."""


CLAIM_HELD = "claim_held"
"""(fork) 身份记录 ``detail`` 里的标记: 这一页因为库里另一位也采用着、本演员又没有身份证据而没采用 (之后对方核对时也算一次「采用着」)."""
CLAIM_EVIDENCED = "claim_evidenced"
"""(fork) 身份记录 detail 的键: 同一外部页的认领者里有身份证据的那几位."""
COSTAR_OVERLAP = "costar_overlap"
"""(fork, 用户 12-21) 身份记录 detail 的键: 与页面重合、却不能证明身份的影片 (``FilmRefs.unproven``: 多人片里页面那位是另一格), 不算作品重合."""
SHARED_PAGE = "shared_page"
"""(fork, 用户 12-21) 身份记录 detail 的键: 同一外部页库里另一位按同一条规则也照用着 (``_apply_page_claims``): 这一页自己的人物编号两边都不写."""
THIN_ZERO_OVERLAP = "thin_zero_overlap"
"""(fork) 身份记录 detail 的键 (旧记录里才有, 用户 12-21 改口径后不再产生): 作品表零重合、窗口内影片不到 3 部时转 ``HELD`` 待核对."""
PAGE_ID_OWNER = "page_id_owner"
"""(fork) 身份记录 detail 的键: 别的页面写着这一页的编号, 但页面名字与生日都对不上她, 不是她 (``actor_unverified.apply_chain``):
这一页的身份编号 (``page_claims.identity_ids``) 不归她."""
ZERO_OVERLAP = "zero_overlap"
"""(fork) 身份记录 detail 的键: 页面作品表与库里该演员的影片零重合 (没判 ``FOREIGN``): 跨站作品号放行时与 ``FOREIGN`` 同一口径 (``_release_by_cross_site_numbers``)."""
FILL_ONLY = "fill_only"
"""(fork) 身份记录 detail 的键: 生日作证认回来的页面 (``_birthday_backed_by``): 只填空; 定艺名时能作「也记着这个名字」的依据, 不算主名的一票."""
BODY_HELD = "body_held"
"""(fork) 身份记录 detail 的键: 短名零重合页因一项身体冲突转待审; 这一行要留给人看, 程序不结案."""
RIVAL_PAGE = "rival_page"
"""(fork) 身份记录 detail 的键: 合并审核未结的两人共有页, 判给对方 (本演员的网址、这一页带来的头像一并撤)."""
CHECKED_ID_KEYS: tuple[str, ...] = ("minnano", "wikidata", "imdb")
"""(fork) 罗马字主名页拿来对照她已采用页的编号: 一致算依据, 不一致算反证. twitter / instagram 一人常有几个号, 不在内."""
NAME_BACKED = "name_backed"
"""(fork) 身份记录 detail 的键: 罗马字主名、另有两条独立依据认回来的页面 (``_latin_page_backing``): 采用但只填空
(不参加计票, 页上的名字不写进别名; 已写进库的编号不再回撤)."""
PAGE_MIXED = "page_mixed"
"""(fork) 身份记录 detail 的键: 作品有重合, 但官方出演者名单冲突超过比例 (``IdentityRules.foreign_conflict_ratio``) 且不少于 ``foreign_min_conflicts`` 部:
页面的作品表混了别人的作品. 页面主名不是展示名 / 可信别名时转 ``HELD`` (``_apply_page_mixed``), 是的话照常采用."""


def _apply_page_claims(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    evidence: Mapping[str, Evidence],
    display_keys: set[str],
    claims: Mapping[str, Sequence[PageClaim]],
    proven_keys: Collection[str] = (),
) -> set[str]:
    """(fork) 同一外部页被两位演员采用时互斥: 本演员对这一页有身份证据 (作品核对通过, 或页面主名就是她不是通用名的展示名) 才用;
    没有就不用 (``HELD``, 进待审), 对方有没有证据都一样 -- 对方也没有时轮到她核对时同样不用, 两边都不采. 两边都有作品证据时
    (页面作品表混了两个人, 或同一个人建了两条) 看页面主名: 主名是对方 (不是通用名) 的展示名、不是她的, 她不用 (进待审,
    原因写明对方); 主名谁都不是的两边照用 (交查重). 返回因此不用的站.

    ``proven_keys``: 她经直接作品核对的页面主名. 页面主名是其中之一、又不是任何一位别的认领者的展示名时, 同「主名是她的展示名」:
    改了展示名, 仍写着旧艺名的页面还是她的.

    (fork, 用户 12-21 第 2 轮) 每一位认领者按同一条规则判 (``_keeps_page``), 结果与谁先处理无关; 两边都用时这一页自己的人物编号
    谁也不写 (``SHARED_PAGE``). 页面上的名字同时列着两人的展示名时记 ``Resolution.same_person_claims`` (调用方进「可能同一人」待审)."""
    held: set[str] = set()
    same_person: list[tuple[str, PageClaim]] = []
    for site, others in claims.items():
        meta = present.get(site)
        if meta is None or site in res.status or not others:
            continue
        page_key = identity_key(meta.name) if meta.name and not is_generic_name(meta.name) else ""
        named = bool(page_key and page_key in display_keys)
        names = "、".join(sorted({o.name for o in others}))
        detail = {**res.assessments[site].detail, "page_claims": sorted(o.actor_id for o in others)}
        page_names = _identity_keys(meta) | ({identity_key(meta.current_name)} if meta.current_name else set())
        if display_keys & page_names:
            same_person.extend(
                (site, o) for o in others if (key := identity_key(o.name)) and key in page_names - display_keys
            )
        owner = [o.name for o in others if o.confirmed and page_key and identity_key(o.name) == page_key]
        rivals = [(o.confirmed, bool(page_key) and identity_key(o.name) == page_key) for o in others]
        mine = (evidence[site] is Evidence.CONFIRMED, named)  # 别的认领者看到的本演员: 只认展示名
        former = page_key in proven_keys and not any(theirs for _, theirs in rivals)
        if former or _keeps_page(mine, rivals):
            if any(_keeps_page(rival, [mine, *rivals[:i], *rivals[i + 1 :]]) for i, rival in enumerate(rivals)):
                detail[SHARED_PAGE] = True
            res.assessments[site] = dataclasses.replace(res.assessments[site], detail=detail)
            continue
        # (fork) 页面主名是通用名时, 名字相同不算证据
        strong = [
            o.name for o in others if o.confirmed or o.profile_match or (page_key and identity_key(o.name) == page_key)
        ]
        res.status[site] = SiteStatus.HELD
        res.reasons[site] = (
            f"同一外部页库里的 {names} 名下也有这一页的快照"
            + (f" ({'、'.join(strong)} 有身份证据)" if strong else "")
            + (
                f", 页面主名是 {'、'.join(owner)} 的展示名、不是本演员的 (作品表可能混了两个人): 不用"
                if evidence[site] is Evidence.CONFIRMED
                else ", 本演员对这一页没有作品证据, 页面主名就是她的展示名, 但这样的名字 (太短或没有汉字) 多人共用, 不能证明是她: 不用"
                if meta.name and identity_key(meta.name) in display_keys
                else ", 本演员对这一页没有作品证据, 页面主名也不是她的展示名: 不用"
            )
        )
        if strong:  # (fork) 别人对这一页有身份证据: 是反证 (``handlers/actor_withdraw.page_disproved``)
            detail[CLAIM_EVIDENCED] = sorted(o.actor_id for o in others if o.name in strong)
        res.assessments[site] = dataclasses.replace(res.assessments[site], detail={**detail, CLAIM_HELD: True})
        held.add(site)
    res.same_person_claims = tuple(same_person)
    return held


def _verify_by_direct_pages(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    refs: FilmRefs | Mapping[str, FilmRefs],
    display_name: str,
    rules: IdentityRules,
) -> tuple[str, ...]:
    """(fork, 用户 12-21 第 2 轮) 她已证实的名字: 展示名, 加直接作品核对通过 (本站自己的作品 / 编号 / 署名对上, 不是转一手) 的页面的主名与现名.
    主名因此成了已证实名字的页面, 当初按共演巧合扣掉的重合片 (``FilmRefs.unproven``) 不再扣, 重新核对; 直到没有新名字 (与站的处理顺序无关)."""
    names: dict[str, str] = {}
    if key := identity_key(display_name or ""):
        names[key] = display_name
    while True:
        grown = False
        for site in sorted(present):
            if res.assessments[site].evidence is not Evidence.CONFIRMED or res.assessments[site].detail.get(PAGE_MIXED):
                continue  # 混了别人作品的页面 (``PAGE_MIXED``) 不替名字作证
            for name in (present[site].name, present[site].current_name):
                if name and (key := identity_key(name)) and key not in names and not is_generic_name(name):
                    names[key] = name
                    grown = True
        for site, meta in sorted(present.items()):
            site_refs = refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())
            if not site_refs.unproven or res.assessments[site].evidence is Evidence.CONFIRMED:
                continue
            if any(identity_key(n) in names for n in (meta.name, meta.current_name) if n):
                again = assess_film_overlap(meta, dataclasses.replace(site_refs, unproven=frozenset()), rules)
                if again.evidence is not res.assessments[site].evidence:
                    res.assessments[site] = again
                    grown = True
        if not grown:
            return tuple(names.values())


def _keeps_page(party: tuple[bool, bool], rivals: Sequence[tuple[bool, bool]]) -> bool:
    """(fork) 同一外部页的几位认领者里这一位用不用这一页: ``party`` / ``rivals`` 是 ``(有作品证据, 页面主名是这一位的展示名)``.
    主名是她的就用; 有作品证据、且没有另一位既有证据主名又是那一位的, 也用."""
    confirmed, named = party
    return named or (confirmed and not any(c and n for c, n in rivals))


def _name_keys(meta: ActorMetadata) -> set[str]:
    return {key for n in (meta.name, *meta.aliases) if n and (key := match_key(n))}


def _loses(vote: FieldVote, site: str) -> bool:
    """该站在这个字段上没站在赢的一边 (冲突里, 或取值不是胜者)."""
    sites = [s for sites in vote.candidates.values() for s in sites]
    if site not in sites:
        return False
    if vote.conflict:
        return True
    return site not in vote.candidates[str(vote.winner)]


FEMALE_ONLY_SITES = frozenset(DEFAULT_FEMALE_ONLY_SITES)
"""只收录女演员的站: 核对通过 (含作品号跨站重合、影片侧佐证) 就视为女性证据, 性别未知的演员据此学到性别."""
CROSS_SITE_MIN_COMMON = 3
"""别的站已核对通过时, 本站作品号与它们至少重合这么多部才放行 (``_release_by_cross_site_numbers``)."""


def _release_by_cross_site_numbers(
    present: Mapping[str, ActorMetadata], assessments: dict[str, Assessment], display_keys: Collection[str] = ()
) -> None:
    """跨站作品号重合放行: 没有库内佐证的站 (``NONE``), 作品号与 **另一个站点组** 已核对通过 (``CONFIRMED`` 且有番号命中) 的站
    重合 >= ``CROSS_SITE_MIN_COMMON`` 部, 判为同一个人 (两个独立站各自的作品表不会碰巧共有 3 部). 判成 ``FOREIGN`` 的站不作证;
    只放行一轮 (不靠刚放行的站再放行别人). 判定依据记在 ``detail.cross_site_numbers`` / ``cross_site_with``.

    (fork) 零重合判成 ``FOREIGN`` 或只差几部待核对 (``THIN_ZERO_OVERLAP``) 的站 (人工维护的作品表漏了库里的片) 也看: 与别的站 (不限站点组:
    抄了本人页面的作品表也还是本人) 已核对通过 (任何依据) 的页面重合够 ``CROSS_SITE_MIN_COMMON`` 部就放行, 重合 1 部起至少不判「不是同一人」、
    不转待核对, 降为 ``NONE`` 照常按名字处置 (按官方名单冲突判的 ``FOREIGN`` 除外, 要够 ``CROSS_SITE_MIN_COMMON`` 部). 按罗马字归页的站混着同音的别人时不作证 (``name_keyed_pages``)."""
    anchors = {
        site: numbers
        for site, meta in present.items()
        if assessments[site].evidence is Evidence.CONFIRMED
        and vouches_for_others(site, meta, display_keys, identity_key)
        and (numbers := {fold_number(n) for n in meta.film_numbers if n})
    }
    for site, meta in present.items():
        a = assessments[site]
        if a.evidence not in (Evidence.NONE, Evidence.FOREIGN) or a.detail.get("shared_only"):
            continue  # 与她同在一份出演名单里的那位 (``shared_only``) 必是另一个人, 作品表重合也不放行
        mine = {fold_number(n) for n in meta.film_numbers if n}
        foreign = a.evidence is Evidence.FOREIGN or bool(a.detail.get(ZERO_OVERLAP))  # 零重合的站同一口径
        released_detail = {k: v for k, v in a.detail.items() if k not in (THIN_ZERO_OVERLAP, ZERO_OVERLAP)}
        if not mine or (not foreign and len(mine) < CROSS_SITE_MIN_COMMON):
            continue
        group = source_group(site)
        best = max(
            (
                (len(mine & theirs), other)
                for other, theirs in anchors.items()
                if other != site and (foreign or source_group(other) != group)
            ),
            default=(0, ""),
        )
        # (fork, Q319, 清单 B-12) 按官方出演者名单冲突判的「不是同一人」, 一两个作品号的重合翻不掉 (够 ``CROSS_SITE_MIN_COMMON`` 部照旧放行)
        disproved = a.evidence is Evidence.FOREIGN and bool(a.detail.get("official_conflict_count"))
        if foreign and not disproved and MIN_COMMON_FILMS <= best[0] < CROSS_SITE_MIN_COMMON:
            assessments[site] = dataclasses.replace(
                a,
                evidence=Evidence.NONE,
                reason=f"{a.reason}; 但与已核对通过的 {best[1]} 作品号重合 {best[0]} 部, 不判不是同一人",
                detail={
                    **released_detail,
                    "cross_site_numbers": sorted(mine & anchors[best[1]])[:20],
                    "cross_site_with": best[1],
                },
            )
            continue
        if best[0] >= CROSS_SITE_MIN_COMMON:
            shared = sorted(mine & anchors[best[1]])[:20]
            assessments[site] = dataclasses.replace(
                a,
                evidence=Evidence.CONFIRMED,
                reason=f"与已核对通过的 {best[1]} 作品号重合 {best[0]} 部",
                detail={**released_detail, "cross_site_numbers": shared, "cross_site_with": best[1]},
            )


def _works_confirmed(a: Assessment) -> bool:
    """(fork) 作品表核对通过: 页面作品和库里影片有相同番号, 或和别的已核对页面的作品表重合 (跨站放行、编号链里按作品表认的).
    只靠名字、影片出演名单 (``cast_name``)、人工确认通过的不算."""
    detail = a.detail
    return a.evidence is Evidence.CONFIRMED and bool(
        detail.get("matched_numbers") or detail.get("cross_site_with") or detail.get("chain") == "films"
    )


def _silent_sites(assessments: Mapping[str, Assessment]) -> frozenset[str]:
    """(fork) 这一次不能替别的页面作证、不算「另有来源」的站."""
    witnesses = {s for s, a in assessments.items() if s in WORKS_WITNESS_SITES and _works_confirmed(a)}
    return PASSIVE_SITES - witnesses


_FINGERPRINT_FIELDS = (
    "name",
    "current_name",
    "birthday",
    "birthplace",
    "height",
    "bust",
    "waist",
    "hip",
    "cup",
    "provider_ids",
)


def snapshot_fingerprint(meta: ActorMetadata) -> str:
    """站点页面快照里「身份相关」字段的指纹: 人工确认「页面就是这个演员」时记下, 之后这些字段变了 (指纹对不上) 确认即失效, 回到待审.

    只取名字、现名、生日、出身地、三围身高、杯、站点人物编号与来源地址的路径; 作品列表、头像、简介、备注、别名、取得时间都不算
    (页面多几部作品、换头像、改简介不是换了一个人; 别名入库前还会按演员页原文剔过作品名, 两边口径不同)."""
    dumped = meta.model_dump(mode="json")
    payload: dict[str, object] = {name: dumped.get(name) for name in _FINGERPRINT_FIELDS}
    if meta.current_name_basis:  # (fork) 按作品署名推出来的现名 (avbase) 随新作品变化, 不是页面本身换了人
        payload["current_name"] = None
    url = meta.source_url
    payload["source_path"] = urlsplit(url).path.rstrip("/") if url else None
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def resolve_site_results(
    results: Mapping[str, ActorMetadata | None],
    refs: FilmRefs | Mapping[str, FilmRefs],
    *,
    display_name: str,
    order: Sequence[str],
    known_names: Mapping[str, frozenset[str]] | None = None,
    blind_sites: Collection[str] = (),
    prior_anchors: Collection[str] = (),
    library: Mapping[str, LibraryValue] | None = None,
    stored: Mapping[str, LibraryValue] | None = None,
    tiers: Mapping[str, str] | None = None,
    placeholders: PlaceholderTable | None = None,
    height_gap: int = DEFAULT_HEIGHT_GAP_CM,
    rules: IdentityRules | None = None,
    external_female: tuple[str, str] | None = None,
    adopted_sites: Collection[str] = (),
    page_claims: Mapping[str, Sequence[PageClaim]] | None = None,
    compilations: Collection[str] = (),
    decided: Collection[str] = (),
    page_ids: Mapping[str, Mapping[str, str]] | None = None,
    two_people: Mapping[str, str] | None = None,
    borrowed: Mapping[str, str] | None = None,
    filled: Mapping[str, object] | None = None,
) -> Resolution:
    """核对每个站点结果并计票. ``results`` 里取不到的站 (``None``) 忽略; ``order`` 是资料来源顺序 (取值先到者优先).

    ``known_names`` 是库里该演员已有的别名 -> 记录过它的站点 (见 ``known_name_origins``); 页面名字对得上别名就不算孤立,
    但只有同一个站 (同组) 记录过的别名不算: 那是上次错配时从这个页面并进来的; 站点记录过的别名还要记录它的站里有锚,
    几个错配的站一起记录的不算. 锚: 本次在场、作品核对通过或页面主名就是展示名, **且本次页面仍列着这个别名**
    (上次错配、这次换成正确页面的站不能替旧别名作证); 本次不在场的记录站, 在 ``prior_anchors`` 里才算
    (调用方用 ``prior_anchor_sites`` 按上次的判定记录给).
    ``external_female`` 是性别未知的演员已有的女性证据 ``(依据, 说明)`` (DMM 女优编号 / 官方出演者栏 / 作品核对通过的女演员专门站, 见
    ``actor_identity_rules.infer_gender``): 有它时放行的站不再因性别未知整条不用 (打破「没性别 -> 不采用 -> 没性别」的循环), 按已知女性的口径核对.
    ``rules`` 是可配置的规则 (``IdentityRules``).
    ``adopted_sites`` (fork) 是人工 / 建议批量确认过「页面就是这个演员」的站: 页面作品表没有零重合 (``FOREIGN``) 时, 按作品核对通过
    (``CONFIRMED``, 依据记「人工确认」) 处理, 之后每次刮削不再把它重判成未采用.
    ``blind_sites`` 是演员性别未知时被放行查询的站 (没有性别证据): 它们没有作品佐证 (``NONE``) 就整条不用 (``UNCHECKED``),
    作品核对通过的站同时给出 ``female_evidence``.
    ``library`` 是库里已有的、经多源核对或人工审定的标量值 (``library_values``), 作为「库内」一票参与最终计票 (找错人的判定仍只看来源本身);
    ``stored`` 是库里已有的全部值 (``stored_values``), 用来判「新值只有一个来源又与库里值差一年以上」转人工审.
    ``refs`` 可按站点各给一份 (各站页面上的「别人」不同, 共演影片的排除不同); 缺的站按没有影片处理.
    ``two_people`` (fork) 是混着她和库里另一位的站 -> 那一位的展示名 (``handlers/actor_mixed_pages.py``).
    ``borrowed`` (fork) 是只靠影片侧佐证核对通过、其实属于库里另一位的站 -> 那一位的展示名 (``handlers/actor_borrowed_name.py``):
    影片侧佐证不成立, 整页不用 (``UNUSED``), 它独家列的名字记 ``Resolution.borrowed_names``.
    ``placeholders`` 是各站的生日占位写法 (``birthday_precision``): 计票时命中占位的生日降精度 (只有年份 / 年月), 只参与年份的表决;
    站点原始结果 (``raw``) 不改, 降精度的站记在 ``Resolution.birthday_demoted``.
    """
    res = Resolution()
    rules = rules or IdentityRules()
    female_only = rules.female_only_sites
    present = {site: meta for site, meta in results.items() if meta is not None}
    links = _apply_name_links(present, refs, display_name, adopted_sites, rules)  # (fork)
    refs = links.refs
    for site, meta in present.items():
        site_refs = refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())
        res.assessments[site] = assess_film_overlap(meta, site_refs, rules)
        assessed = res.assessments[site]
        if site in adopted_sites and assessed.evidence is Evidence.NONE:
            res.assessments[site] = Assessment(
                Evidence.CONFIRMED,
                assessed.common,
                assessed.listed,
                "人工确认页面就是这个演员",
                window=assessed.window,
                detail={**assessed.detail, "adopted": True},
            )
    borrowed = {s: who for s, who in (borrowed or {}).items() if s in present and s not in adopted_sites}
    for site, other in borrowed.items():  # (fork) 要在认名字、当锚之前去掉
        a = res.assessments[site]
        detail = {k: v for k, v in a.detail.items() if k not in ("cast_name", "cast_matched_numbers")}
        res.assessments[site] = Assessment(
            Evidence.NONE, listed=a.listed, reason=a.reason, detail={**detail, "borrowed_name": other}
        )
    for site, name in links.rejected.items():  # (fork) 同上
        a = res.assessments[site]
        detail = {k: v for k, v in a.detail.items() if k not in ("cast_name", "cast_matched_numbers")}
        res.assessments[site] = Assessment(
            Evidence.NONE, listed=a.listed, reason=a.reason, detail={**detail, "doubted_name": name}
        )
    rival_pages = {  # (fork) 合并审核未结、判给对方的共有页: 同样要在认名字、当锚、跨站放行之前去掉
        site: others
        for site, others in (page_claims or {}).items()
        if site in present and site not in adopted_sites and site not in borrowed and any(o.blocks for o in others)
    }
    for site, others in rival_pages.items():
        a = res.assessments[site]
        detail = {
            k: v for k, v in a.detail.items() if k not in ("cast_name", "cast_matched_numbers", "matched_numbers")
        }
        res.assessments[site] = Assessment(
            Evidence.NONE,
            listed=a.listed,
            reason=a.reason,
            detail={**detail, "page_claims": sorted(o.actor_id for o in others), CLAIM_HELD: True, RIVAL_PAGE: True},
        )
    _mark_predebut_pages(res, present, display_name)
    res.verified_names = _verify_by_direct_pages(res, present, refs, display_name, rules)
    display_keys = {key for key in (identity_key(display_name),) if key} if display_name else set()
    _release_by_cross_site_numbers(
        {s: m for s, m in present.items() if s not in rival_pages}, res.assessments, display_keys
    )
    from .actor_unverified import apply_chain, settle_unadopted  # noqa: PLC0415  # 成环: aggregate.actor_unverified 依赖回本模块

    apply_chain(res, present, refs, display_name, compilations, placeholders)  # (fork) 经她核对通过的页面能证明是她的
    from .actor_conflict_settle import library_birthday_unbacked, settle_votes  # noqa: PLC0415  # 成环: aggregate.actor_conflict_settle 依赖回本模块

    for site, ids in (page_ids or {}).items():  # (fork) 站点自己的人物编号记进身份记录, 供别的演员核对「同一外部页」
        if site in res.assessments and ids:
            res.assessments[site] = dataclasses.replace(
                res.assessments[site], detail={**res.assessments[site].detail, "page_ids": dict(ids)}
            )
    evidence = {site: a.evidence for site, a in res.assessments.items()}
    mixed_held: set[str] = set()
    for site, other in borrowed.items():  # (fork)
        res.status[site] = SiteStatus.UNUSED
        res.reasons[site] = (
            f"页面主名「{present[site].name}」是库里「{other}」的名字, 写本人展示名的来源比写它的多: 这一页是那一位的, 不用"
        )
    listed_too = [  # (fork) 判给那一位的页面也列着本演员的展示名: 两人可能是同一人, 只提审不合并
        (site, PageClaim(0, other, False))
        for site, other in borrowed.items()
        if display_keys & _identity_keys(present[site])
    ]
    for site, others in rival_pages.items():
        names = "、".join(sorted({o.name for o in others if o.blocks}))
        res.status[site] = SiteStatus.HELD
        res.reasons[site] = f"同一外部页库里的 {names} 也收着, 页面列的是她的名字, 两人的合并审核未结: 等审核结案"
        if display_keys & _identity_keys(present[site]):
            listed_too.extend((site, o) for o in others if o.blocks)
    for site, name in links.rejected.items():  # (fork)
        res.status[site] = SiteStatus.UNUSED
        res.reasons[site] = (
            f"「{name}」与展示名的联系只有一处, 同一部片的出演名单又把两人并列: 这一页不用, 这个名字不写进别名"
        )
    # (fork, 用户 12-21 第 2 轮) 她自己的名字只认展示名、直接核对通过的页面的主名与没有站点来源的别名 (手工 / 合并 / 旧 NFO):
    # 库里站点写进去的别名每遍重算都可能变, 拿它作证结果不收敛
    own_keys = {
        key
        for key in (
            *(identity_key(n) for n in res.verified_names),
            *(identity_key(n) for n, origin in (known_names or {}).items() if not origin),
        )
        if key
    }
    for site, a in res.assessments.items():
        if a.evidence is Evidence.FOREIGN:
            res.status[site] = SiteStatus.FOREIGN
            res.reasons[site] = a.reason
        elif a.evidence is Evidence.CONFIRMED and a.detail.get(PAGE_MIXED) and site in present:
            page_name = identity_key(present[site].name or "")
            if not (
                page_name and page_name in own_keys
            ):  # (fork, 用户 12-21) 页面混了别人的作品, 主名又不是她: 判不了, 待核对
                res.status[site] = SiteStatus.HELD
                debut = a.detail.get("debut")
                res.reasons[site] = (
                    f"{a.reason}, 但页面作品最早 {a.detail.get('films_oldest')}, 她 {debut} 才出道, 页面主名也没有别的来源提到:"
                    " 页面混了别人的作品, 待核对"
                    if debut
                    else f"{a.reason}, 但官方出演者名单冲突超过比例, 页面混了别人的作品且主名不是她: 判不了, 待核对"
                )
                mixed_held.add(site)
    proven_keys = {identity_key(n) for n in res.verified_names}
    claim_held = _apply_page_claims(res, present, evidence, display_keys, page_claims or {}, proven_keys)
    claim_held |= set(rival_pages)
    res.same_person_claims = (*res.same_person_claims, *listed_too)
    if external_female is not None:
        res.female_evidence, res.gender_basis = external_female
    for site in blind_sites:
        a = res.assessments.get(site)
        if a is None or site in res.status:  # 已有处置 (同一外部页被别人采用、作品表只差几部待核对) 的不改
            continue
        if a.evidence is Evidence.NONE and external_female is None:
            res.status[site] = SiteStatus.UNCHECKED
            res.reasons[site] = "性别未知时放行的站, 没有作品佐证, 无法确认是同一个人"
        elif (
            a.evidence is Evidence.CONFIRMED
            and res.female_evidence is None
            and (a.detail.get("matched_numbers") or a.detail.get("matched_titles_by_date") or site in female_only)
        ):
            # 性别认番号证据; 女演员专门站作品核对通过 (含标题加日期) 也算.
            res.female_evidence = site
            res.gender_basis = f"female_only_site:{site}" if site in female_only else f"作品番号核对通过:{site}"
    _apply_birthday_contradiction(res, present, evidence, display_name)
    _apply_namesake_body(res, present, display_name, placeholders, adopted_sites)  # (fork)
    _apply_misfiled_pages(res, present, display_name, refs, placeholders, adopted_sites)
    _apply_two_people_pages(res, present, display_name, two_people or {}, adopted_sites)
    _apply_occupation(res, present, display_name)
    _apply_alias_only_contradiction(res, present)
    _apply_namesake_page(res, present, display_name, refs)
    body_held = _apply_short_name_body(res, present, rules, refs, display_keys)  # (fork)
    known = {identity_key(n): origin for n, origin in (known_names or {}).items() if identity_key(n)}
    stored_known = known
    # 站点记录过的已有别名, 只有记录它的站里有「锚」(作品核对通过或页面主名就是展示名, 且本次页面仍列着这个别名;
    # 不在场的站看 prior_anchors) 才作数:
    # 几个错配的站一起把别人的名字并进别名后, 不能再拿这个别名互相作证 (Q181). 没有站点记录过的 (手工、旧 NFO) 照旧.
    # (fork) 只凭通用名 (短假名、太短或不含汉字假名, ``is_generic_name``) 对上展示名的页面不当锚: 同名的人多, 不能替页面上的别名作证.
    silent = _silent_sites(res.assessments)  # (fork)
    anchors = {
        site
        for site, meta in present.items()
        if site not in res.status
        and site not in silent
        and (
            evidence[site] is Evidence.CONFIRMED
            or (meta.name and identity_key(meta.name) in display_keys and not is_generic_name(meta.name))
        )
    }
    trusted: dict[str, frozenset[str]] = {}
    for key, origin in stored_known.items():
        if not origin:
            trusted[key] = origin
            continue
        kept = frozenset(o for o in origin if o not in present and o in prior_anchors)
        if kept:
            trusted[key] = kept
    # (fork, 用户 12-21 第 2 轮) 本次在场的锚页面列着的名字直接从快照取, 不看库里存没存过这个别名 (库里别名随每遍重算变, 结果不收敛)
    for site in sorted(anchors):
        for key in _identity_keys(present[site]):
            trusted[key] = trusted.get(key, frozenset()) | {site}
    known = trusted
    counter_sites = {site for site, a in res.assessments.items() if a.counter}
    usable = {site: meta for site, meta in present.items() if site not in res.status}
    prefer = {site for site, meta in usable.items() if meta.name and identity_key(meta.name) in display_keys}
    if borrowed:  # (fork) 别的照用页面也列着的名字不算独家
        kept_keys = {k for m in usable.values() for k in _identity_keys(m)} | display_keys
        res.borrowed_names = tuple(
            dict.fromkeys(
                n
                for site in sorted(borrowed)
                for n in (present[site].name, present[site].current_name, *present[site].aliases)
                if n and identity_key(n) not in kept_keys
            )
        )
    res.borrowed_names = tuple(dict.fromkeys((*res.borrowed_names, *links.names)))  # (fork)
    weak = weak_sites(res, usable)
    # (fork) 以下只管生日计票; 别名与外部编号仍按弱页面处理
    birthdays = {site: meta.birthday for site, meta in usable.items() if site not in BIRTHDAY_PASSIVE_SITES}

    def is_placeholder(site: str, day: str) -> bool:
        return placeholders is not None and placeholders.unwitnessed(site, day)

    weak -= agreeing_sites(weak, birthdays, is_placeholder, source_group)
    if display_name and not is_generic_name(display_name):
        direct = {
            s
            for s in usable
            if (a := res.assessments[s]).evidence is Evidence.CONFIRMED
            and not a.detail.get("chain")  # 经别的核对通过页面证明的也是转一手
            and (a.common or not a.detail.get("cross_site_with"))
        }
        weak -= outnumbering_sites(weak & prefer, birthdays, direct, is_placeholder, source_group)
    if "birthday" in {**(library or {}), **(stored or {})} or any(birthdays.values()):
        weak |= BIRTHDAY_PASSIVE_SITES  # (fork)
    voting_input = {s: m.model_copy(update={"birthday": None}) if s in weak else m for s, m in usable.items()}
    written = {s: m.birthday for s, m in usable.items()}
    voting, library = demote_birthdays(voting_input, library, res, placeholders, written)
    voting, library = _shift_for_vote(voting, library, res, written)  # (fork, Q538) 占位按页面原值判过之后才挪
    votes = vote_fields(voting, evidence, order=order, preferred=prefer, tiebreak_fields=TIEBREAK_FIELDS)

    # 无证据、冲突、名字孤立: 视同错人. 冲突各方都孤立时谁也不判.
    suspects: set[str] = set()
    for vote in votes.values():
        parties = {s for sites in vote.candidates.values() for s in sites}
        if len({source_group(s) for s in parties}) < 2:
            continue
        isolated = {
            s
            for s in parties
            if evidence[s] is Evidence.NONE and _name_isolated(s, usable, display_keys, known, counter_sites)
        }
        if isolated and len(isolated) < len(parties) and all(_loses(vote, s) for s in isolated):
            suspects.update(isolated)
    for site in suspects:
        res.status[site] = SiteStatus.SUSPECT
        res.reasons[site] = "无作品佐证, 与其它独立来源冲突, 页面名字没有别的来源提到"
    usable = {site: meta for site, meta in usable.items() if site not in suspects}
    voting = {site: meta for site, meta in voting.items() if site not in suspects}
    # 没有作品证据时只认名字: 页面主名得是展示名、可信的已有别名, 或别的独立来源里「锚定」的页面
    # (作品核对通过, 或主名就是展示名 / 可信别名) 列着的名字. 没锚定的页面互相报同一个主名不算佐证
    # (常是按同一个搜索词搜到的同一个错人); 展示名只出现在页面别名里也不算.
    anchored = {
        site: meta
        for site, meta in usable.items()
        if evidence[site] is Evidence.CONFIRMED or _main_name_known(site, meta, display_keys, known)
    }
    # (fork) 只凭通用名主名锚定的页面自己照常采用, 但不替别的页面的主名作证 (通用名页面上的别名常是同名的另一个人).
    vouchers = {
        site: meta
        for site, meta in anchored.items()
        if site not in silent
        and (evidence[site] is Evidence.CONFIRMED or not (meta.name and is_generic_name(meta.name)))
    }
    unvouched: set[str] = set()
    removed_sites: set[str] = set()
    fill_only: set[str] = set()
    lacking: set[str] = set()

    def disproved(site: str, meta: ActorMetadata) -> bool:
        """(fork) 这一页有没有反证 (作品对不上, 一页两人, 生日相差远, 身体冲突, 编号冲突); 没有的只是依据不够."""
        a = res.assessments[site]
        others = {s: m for s, m in usable.items() if s != site}
        return bool(
            a.counter
            or a.detail.get(PAGE_MIXED)
            or "身高" in body_contradiction(site, meta, others, rules)
            # 只看生日不算反证: 差够年数、名字也不是她的才算
            or (_far_birth_year(site, meta, others, rules) and identity_key(meta.name or "") not in display_keys)
            or (_id_conflict(site, meta, anchored) and not _id_gap_excused(site, meta, res, usable, anchored))
        )

    for site, meta in usable.items():
        # 没有主名的页面 (现有爬虫都给主名, 只在替身数据里见到) 无从按名字判断, 照旧不拦.
        if site in anchored or not meta.name:
            continue
        key = identity_key(meta.name)
        group = source_group(site)
        if not is_generic_name(meta.name) and any(
            key in _identity_keys(other) for s, other in vouchers.items() if source_group(s) != group
        ):  # (fork) 通用名 (罗马字、短假名) 主名出现在别的页面别名里不算佐证: 不同汉字的名字罗马字相同
            continue
        a = res.assessments[site]
        named_linked = _alias_supported(site, meta, display_keys, known)
        if named_linked and (  # (fork) 罗马字主名页另有两条独立依据
            backing := _latin_page_backing(
                site, res, usable, vouchers, display_name, display_keys, rules, anchored, placeholders
            )
        ):
            res.reasons[site] = f"页面主名是罗马字; {backing}; 只填空"
            res.assessments[site] = dataclasses.replace(a, detail={**a.detail, NAME_BACKED: True, FILL_ONLY: True})
            fill_only.add(site)  # 罗马字页的数值常不准: 不参加计票, 不改已有的值
            continue
        named = "展示名只出现在页面别名里" if named_linked else "页面名字里没有展示名"
        full_linked = _full_name_linked(site, meta, display_keys, known)  # (fork, 用户 12-27) 短名 / 罗马字对上不算
        if named_linked and not full_linked:
            named = f"{named} (对得上的只有短名或罗马字)"
        # (fork) 「唯一的信息来源」看所有还在的页面 (几个没锚定的页面互相报同一个错人时, 谁也不是唯一来源)
        verdict, why = _unsettled_verdict(
            site,
            meta,
            a,
            anchored,
            rules,
            others_with_profile=usable,
            name_linked=full_linked,
            silent=silent,
            shown=display_name,
        )
        if (
            verdict is SourceVerdict.USE
        ):  # (fork) 单一来源、不是占位、没有冲突: 留在计票里, 依据记在身份记录 (用户 12-18 #9)
            res.reasons[site] = f"页面主名不是这个演员, {named}; {why}"
            continue
        if (  # (fork) 主名只是写法不同 (别的页面没这么写) 的本人页: 别名里有本人名, 另有别名与核对通过的页面相同
            a.window < MIN_TITLE_ONLY_REVIEW_FILMS
            and (proof := _shared_alias_page(site, res, usable, evidence, display_keys))
            and (backer := _birthday_backed_by(site, res, usable, anchored, placeholders))
        ):
            res.reasons[site] = (
                f"页面别名里有本人名, 与核对通过的 {proof[0]} 页另有共同名字「{proof[1]}」, 生日与 {backer} 一致"
            )
            continue
        if (
            a.window < MIN_TITLE_ONLY_REVIEW_FILMS  # 标题窗口内零重合的只进审核, 不靠生日放行
            and key in stored_known  # 通用名别名也算: 还要生日一致; 页面不必列新艺名
            # 只有本站记过的别名不能反过来降级带 DMM 女优编号的本站页 (它能按编号认); 别的页照旧只填空, 不然变成不采用
            and (_trusted(key, stored_known[key], source_group(site)) or not (meta.provider_ids or {}).get("fanza"))
            and (backer := _birthday_backed_by(site, res, usable, anchored, placeholders))
        ):
            res.reasons[site] = f"页面主名不是这个演员, 主名是已知别名, 生日与 {backer} 一致, 只填空"
            res.assessments[site] = dataclasses.replace(a, detail={**a.detail, FILL_ONLY: True})
            fill_only.add(site)
            continue
        if verdict is SourceVerdict.NO_USE:
            res.status[site] = SiteStatus.UNUSED
            res.reasons[site] = f"页面主名不是这个演员, {named}; {why}"
        else:
            res.status[site] = SiteStatus.HELD
            res.reasons[site] = f"页面主名不是这个演员, {named}, 没有作品证据; {why}"
            unvouched.add(site)
        removed_sites.add(site)
        if res.status[site] is SiteStatus.UNUSED and not disproved(site, meta):
            lacking.add(site)
    res.unvouched_sites = frozenset(unvouched | claim_held | mixed_held | body_held)
    res.lacking_sites = frozenset(lacking)
    res.fill_only_sites = frozenset(fill_only)
    usable = {site: meta for site, meta in usable.items() if site not in removed_sites}
    voting = {site: meta for site, meta in voting.items() if site not in removed_sites | fill_only}
    voting = {
        site: meta.model_copy(update={"birthday": None}) if site in res.far_birthday_sites else meta
        for site, meta in voting.items()
    }
    voting = {site: sane_profile(meta) for site, meta in voting.items()}  # (fork) 英寸三围、不是地名的出身地
    voting = drop_lone_stash_box(voting)  # (fork)
    if library and "birthday" in library and "birthday" not in decided:  # (fork, Q526)
        pages = {site: str(m.birthday) for site, m in voting.items() if m.birthday}
        if library_birthday_unbacked(str(library["birthday"].value), pages, evidence):
            stored = {**(stored or {}), "birthday": library["birthday"]}  # 差一年以上的单一来源新值仍转人工
            library = {name: value for name, value in library.items() if name != "birthday"}
    res.votes = vote_fields(
        voting,
        evidence,
        order=order,
        preferred=prefer & usable.keys(),
        tiebreak_fields=TIEBREAK_FIELDS,
        library=library,
        stored=stored,
        tiers=tiers,
        height_gap=height_gap,
    )
    _keep_filled_ties(res.votes, filled or {})  # (fork)
    apply_year_only_rule(res.votes)
    current = {**(library or {}), **(stored or {})}
    settle_votes(
        res.votes,
        voting,
        evidence=evidence,
        stored=current,
        verified=set(library or {}),
        decided=decided,
        order=order,
        tiers=tiers,
        filled=filled,
    )  # (fork)
    if "birthday" not in decided:  # (fork)
        _hold_group_birthday(res.votes, usable, res.birthday_demoted, current)
    _settle_measurement_set(res.votes, voting, evidence, current, decided, order)  # (fork)
    for site in usable:
        res.status[site] = SiteStatus.ACCEPTED
    res.kept = usable
    res.disproved_held = frozenset(
        site
        for site, status in res.status.items()
        if status is SiteStatus.HELD
        and (meta := present.get(site)) is not None
        and _far_birth_year(site, meta, usable, rules)
        and (
            identity_key(meta.name or "") not in display_keys
            or "身高" in body_contradiction(site, meta, usable, rules or IdentityRules())
        )
    )
    settle_unadopted(res, present, refs)  # (fork) 没采用的页面按规则结案
    return res


_WIKI_LEAD_BIRTHDAY = re.compile(
    r"[（(][^（()）]{0,60}?((?:19|20)\d\d)年(?:（[^）]*）)?\s*(\d{1,2})月(\d{1,2})日\s*[-‐–—－〜~]"
)
"""(fork) 日文维基首句「（かな、1994年11月17日- ）」里的生日."""


_WIKIPEDIA_BIRTHDAY_FROM: dict[str | None, str] = {"wikidata": "Wikidata P569", "infobox": "维基信息框"}
"""(fork) 维基百科快照的 ``birthday_from`` -> 待审说明里的出处叫法."""


def group_birthday_conflict(
    metas: Mapping[str, ActorMetadata], ignored: Collection[str] = ()
) -> tuple[dict[str, tuple[str, ...]], str] | None:
    """(fork) 维基条目本身 (结构化字段、正文首句、wikidata) 的完整生日自相矛盾, 别的独立来源组又一个都不支持时, 返回 ``(各值 -> 出处, 说明)``.

    同组的 ``PASSIVE_SITES`` (tmdb) 与 avbase 不参与判矛盾; tmdb 写着其中某个值时只列进出处. ``ignored`` 是生日按占位写法
    降了精度的站. 错开一天的算同一个生日."""
    entry: list[tuple[str, str, date, str]] = []  # (站, 出处叫法, 日, 原值)
    listed: list[tuple[str, str, date, str]] = []
    others: list[date] = []
    for site, meta in metas.items():
        if site in ignored:
            continue
        origin = _WIKIPEDIA_BIRTHDAY_FROM.get(meta.birthday_from, "Wikidata P569 或信息框 (快照没记是哪一处)")
        found = [({"wikipedia": origin, "wikidata": "Wikidata P569"}.get(site, site), str(meta.birthday or ""))]
        if site == "wikipedia" and (lead := _WIKI_LEAD_BIRTHDAY.search((meta.overview or "")[:250])):
            found.append(("维基正文首句", f"{lead[1]}-{int(lead[2]):02d}-{int(lead[3]):02d}"))
        for label, value in found:
            if date_precision(value) != "day" or len(value) < 10:
                continue
            with contextlib.suppress(ValueError):
                item = (site, label, date.fromisoformat(value[:10]), value)
                if source_group(site) != "wikipedia":
                    others.append(item[2])
                elif site in _WIKI_ENTRY_PAGES:
                    entry.append(item)
                elif site in PASSIVE_SITES:
                    listed.append(item)
    if all(abs((a[2] - b[2]).days) <= 1 for a in entry for b in entry):
        return None
    if any(abs((day - other).days) <= 1 for _, _, day, _ in entry for other in others):
        return None
    days = {value: day for _, _, day, value in entry}
    all_items = entry + [item for item in listed if item[3] in days]
    values = {value: tuple(dict.fromkeys(site for site, _, _, v in all_items if v == value)) for value in days}
    note = "维基条目自己的生日前后不一, 没有别的独立来源支持任一值, 不自动取: " + "; ".join(
        f"{value} ({'、'.join(label for _, label, _, v in all_items if v == value)})" for value in days
    )
    return values, note


_WIKI_ENTRY_PAGES: frozenset[str] = frozenset({"wikipedia", "wikidata"})
"""(fork) 页面就是维基条目本身的站: 生日矛盾只在它们之间比."""


_WIKI_ENTRY_SITES: frozenset[str] = frozenset({"wikipedia", "wikidata", "tmdb"})
"""(fork) 生日直接出自维基条目的站 (avbase 同组但页面是它自己整理的, 由它定的值不受这条影响)."""


def group_birthday_holds(
    values: Collection[str], winner: object, winner_site: str | None, kept: LibraryValue | None
) -> bool:
    """(fork) 胜出的值要不要因为维基条目自相矛盾 (``values``) 压下来: 它是那几个值之一, 而且出自维基这组."""
    if str(winner) not in values or winner_site not in _WIKI_ENTRY_SITES | {LIBRARY_SITE}:
        return False
    if winner_site == LIBRARY_SITE and kept is not None:
        origin = kept.origin.partition(":")[0]
        return not origin or source_group(origin) == "wikipedia"  # 现值记着别的来源组: 有独立支持
    return True


def _hold_group_birthday(
    votes: dict[str, FieldVote],
    metas: Mapping[str, ActorMetadata],
    ignored: Collection[str],
    current: Mapping[str, LibraryValue],
) -> None:
    """(fork) ``group_birthday_conflict`` 命中、胜出的又是维基条目里那几个值之一时改成冲突: 保留库里现值 (空就空), 转待审."""
    vote, found = votes.get("birthday"), group_birthday_conflict(metas, ignored)
    if found is None or vote is None or vote.conflict:
        return
    if not group_birthday_holds(found[0], vote.winner, vote.winner_site, current.get("birthday")):
        return
    votes["birthday"] = FieldVote("birthday", None, True, found[0], settled=found[1])


STASH_BOX_SITES: frozenset[str] = frozenset({"stashdb", "javstash"})
"""(fork) stash-box 系: 罩杯常比日本来源小一两个字母, 胸围有的给的是胸罩下围, 不单独填空."""


def drop_lone_stash_box(metas: Mapping[str, ActorMetadata]) -> dict[str, ActorMetadata]:
    """(fork) 罩杯 / 胸围只有 stash-box 系给值时去掉这个值; 别的来源给了值时它照常参与计票. 不改入参."""
    out = dict(metas)
    for name in ("cup", "bust"):
        if any(getattr(m, name) not in (None, "") for site, m in out.items() if site not in STASH_BOX_SITES):
            continue
        for site in STASH_BOX_SITES & out.keys():
            out[site] = out[site].model_copy(update={name: None})
    return out


def _keep_filled_ties(votes: dict[str, FieldVote], filled: Mapping[str, object]) -> None:
    """(fork) 身高三围打平时库里现值 (``filled``) 就是打平的一方则留着: 分不出哪个错, 不换. 打平指只按站点顺序取值, 或给现值与给胜者的
    独立来源组数同为最多 (靠来源档次等分出的胜负不算数)."""
    for name in ("height", *_MEASUREMENT_SET):
        vote, value = votes.get(name), filled.get(name)
        if vote is None or value is None or vote.conflict or str(value) not in vote.candidates:
            continue
        groups = {v: len({source_group(s) for s in sites if s != LIBRARY_SITE}) for v, sites in vote.candidates.items()}
        most = max(groups.values())
        level = groups[str(value)] == most and sum(n == most for n in groups.values()) > 1
        if not level and (vote.tiebreak != "priority" or str(value) not in vote.tied):
            continue
        if str(value) != str(vote.winner):
            site = vote.candidates[str(value)][0]
            votes[name] = dataclasses.replace(vote, winner=value, winner_site=site, kept_filled=True)


_MEASUREMENT_SET = ("bust", "waist", "hip")
_WELL_BACKED = 4
_BARELY_BACKED = 2
"""(fork) 换整套时, 某项从 ``_WELL_BACKED`` 组以上支持的值换成 ``_BARELY_BACKED`` 组以下的算差很多, 不换."""


def _settle_measurement_set(
    votes: dict[str, FieldVote],
    voting: Mapping[str, ActorMetadata],
    evidence: Mapping[str, Evidence],
    current: Mapping[str, LibraryValue],
    decided: Collection[str],
    order: Sequence[str],
) -> None:
    """(fork) 胸、腰、臀各自投票, 可能拼出哪个来源都没有的一套. 三项选完后不是任何一个来源的整套时, 从至少两个独立来源组写着的整套里选:
    三项各自写同一个值的来源组数之和最大的, 再比写这一整套的组数, 再取与逐项结果相差最少的, 最后看作品核对通过的站数与资料来源顺序.
    没有这样的整套、某项要从很多组支持的值换成很少组支持的、或三项里有用户定的值时, 照逐项结果."""
    if any(name in decided for name in _MEASUREMENT_SET):
        return
    written: dict[tuple[int, int, int], list[str]] = {}
    backing: list[dict[int, set[str]]] = [{}, {}, {}]
    for site, meta in voting.items():
        values = (meta.bust, meta.waist, meta.hip)
        for found, value in zip(backing, values, strict=True):
            if value is not None:
                found.setdefault(value, set()).add(source_group(site))
        bust, waist, hip = values
        if bust is not None and waist is not None and hip is not None:
            written.setdefault((bust, waist, hip), []).append(site)

    def result(name: str) -> object:
        vote = votes.get(name)
        if vote is not None and not vote.conflict and vote.winner_site != LIBRARY_SITE:
            return vote.winner
        kept = current.get(name)
        return kept.value if kept is not None else None

    results = tuple(result(name) for name in _MEASUREMENT_SET)
    if results in written:
        return
    rank = {site: index for index, site in enumerate(order)}

    def supported(index: int, value: object) -> int:
        return len(backing[index].get(value, ())) if isinstance(value, int) else 0

    def much_worse(values: tuple[int, int, int]) -> bool:
        return any(
            supported(i, now) >= _WELL_BACKED and supported(i, value) <= _BARELY_BACKED
            for i, (now, value) in enumerate(zip(results, values, strict=True))
        )

    def strength(values: tuple[int, int, int]) -> tuple[int, int, int, int, int]:
        sites = written[values]
        items = sum(supported(i, value) for i, value in enumerate(values))
        gap = sum(abs(value - now) for value, now in zip(values, results, strict=True) if isinstance(now, int))
        confirmed = sum(evidence.get(site) is Evidence.CONFIRMED for site in sites)
        first = min(rank.get(s, len(rank)) for s in sites)
        return items, len({source_group(s) for s in sites}), -gap, confirmed, -first

    shared = [v for v, sites in written.items() if len({source_group(s) for s in sites}) >= 2 and not much_worse(v)]
    if not shared:
        return
    best = max(shared, key=strength)
    sites = sorted(written[best], key=lambda s: rank.get(s, len(rank)))
    groups = len({source_group(s) for s in sites})
    for name, value in zip(_MEASUREMENT_SET, best, strict=True):
        vote = votes.get(name) or FieldVote(name, value, False, {})
        votes[name] = dataclasses.replace(
            vote,
            winner=value,
            winner_site=sites[0],
            conflict=False,
            groups=groups,
            tied=(),
            tiebreak="",
            single_source=False,
            settled="",
            whole_set=tuple(sites),
            candidates={str(value): tuple(sites), **vote.candidates},
        )


def _shared_alias_page(
    site: str,
    res: Resolution,
    usable: Mapping[str, ActorMetadata],
    evidence: Mapping[str, Evidence],
    display_keys: set[str],
) -> tuple[str, str] | None:
    """(fork) ``site`` 页的别名里有本人名 (全名), 又和另一个独立来源组的核对通过页面另有一个共同的全名 (不是本人名): 返回 (那一站, 名字).
    ``site`` 有作品反证, 或作品表与库里影片零重合 (``ZERO_OVERLAP``; 另有已采用页面时作品对不上不采用) 的不算. 主名是通用名 (罗马字等) 的不算: 认不出是她的哪个名字 (stashdb 这类罗马字页数值常不准)."""

    def full_names(names: Sequence[str | None]) -> dict[str, str]:
        return {identity_key(n): n for n in names if n and not (is_weak_name(n) or is_generic_name(n))}

    meta = usable[site]
    own = full_names((meta.name, meta.current_name, *meta.aliases))
    if not meta.name or is_generic_name(meta.name):
        return None
    mine = res.assessments[site]
    if mine.counter or mine.detail.get(ZERO_OVERLAP) or not full_names(meta.aliases).keys() & display_keys:
        return None
    for other, page in sorted(usable.items()):
        if other == site or evidence.get(other) is not Evidence.CONFIRMED or source_group(other) == source_group(site):
            continue
        if res.assessments[other].detail.get(PAGE_MIXED):
            continue
        theirs = full_names((page.name, page.current_name, *page.aliases))
        if shared := sorted(own.keys() & theirs.keys() - display_keys - {""}):
            return other, own[shared[0]]
    return None


def _birthday_backed_by(
    site: str,
    res: Resolution,
    usable: Mapping[str, ActorMetadata],
    anchored: Mapping[str, ActorMetadata],
    placeholders: PlaceholderTable | None,
) -> str:
    """(fork) 给 ``site`` 的生日作证的站 (没有是空串): 作品核对通过、已采用、别的独立来源组的页面写着同一个完整日期 (占位写法不算),
    且没有反证: ``site`` 有作品反证或生日不参与计票, 或核对通过的页面里与它差一年以上的来源组多过同一天的."""

    def full_day(name: str, meta: ActorMetadata) -> str:
        day = meta.birthday or ""
        if days_apart(day, day) is None or (placeholders is not None and placeholders.unwitnessed(name, day)):
            return ""
        return day[:10]

    day = full_day(site, usable[site])
    if not day or site in res.far_birthday_sites or res.assessments[site].counter:
        return ""
    same: dict[str, str] = {}
    far: set[str] = set()
    for other, meta in anchored.items():
        a = res.assessments[other]
        if other == site or a.evidence is not Evidence.CONFIRMED or a.detail.get(PAGE_MIXED):
            continue
        if other in res.far_birthday_sites or not (theirs := full_day(other, meta)):
            continue
        if theirs == day:
            same.setdefault(source_group(other), other)
        elif (days_apart(theirs, day) or 0) >= 365:
            far.add(source_group(other))
    same.pop(source_group(site), None)
    return "" if not same or len(far) > len(same) else min(same.values())


def body_contradiction(
    site: str,
    meta: ActorMetadata,
    others: Mapping[str, ActorMetadata],
    rules: IdentityRules,
    carriers: Mapping[str, ActorMetadata] | None = None,
) -> str:
    """(fork) 页面的生日年份或身高, 与两个以上独立来源组一致给出的值冲突 (差到 ``rules.birth_year_conflict`` 年 /
    ``rules.height_conflict_cm`` 厘米), 而且别的独立来源里没有一个和页面一致: 返回冲突说明, 没有返回空串.

    ``carriers``: 已采用的页面; 页面的值本身已由另一来源组的其中一页给出时 (生日差不到两天, 有的站常早一天; 身高相同) 那一项不算冲突."""
    group = witness_group(site)
    carried = [page for other, page in (carriers or {}).items() if witness_group(other) != group]
    found: list[str] = []
    fields = (
        ("生日年份", rules.birth_year_conflict, lambda m: _year(m.birthday)),
        ("身高", rules.height_conflict_cm, lambda m: m.height),
    )
    for label, limit, read in fields:
        mine = read(meta)
        if not mine:
            continue
        if label == "身高":
            given = any(page.height == mine for page in carried)
        else:
            given = any(
                (apart := days_apart(meta.birthday, page.birthday)) is not None and apart <= 1 for page in carried
            )
        if given:
            continue
        theirs: dict[str, set[int]] = {}
        for other, page in others.items():
            if witness_group(other) != group and (value := read(page)):
                theirs.setdefault(witness_group(other), set()).add(value)
        backers = Counter(value for values in theirs.values() for value in values)
        if any(  # 放过冲突: 资料被动的站一家和页面一致不算
            (value := read(page)) and abs(value - mine) < limit
            for other, page in others.items()
            if other not in PASSIVE_SITES and witness_group(other) != group
        ):
            continue
        if agreed := sorted(value for value, n in backers.items() if n >= 2):
            found.append(f"{label} {mine} 对 {'/'.join(str(v) for v in agreed)}")
    return ", ".join(found)


def _apply_short_name_body(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    rules: IdentityRules,
    refs: FilmRefs | Mapping[str, FilmRefs],
    display_keys: set[str],
) -> set[str]:
    """(fork) 零重合、主名是短名或通用名的页面, 名字本身认不出人: 生日年份和身高都与多来源一致值冲突的是同名的别人,
    只有一项冲突的待核对. 库里她的影片少于 ``rules.short_name_min_films`` 部时零重合说明不了什么, 不判. 返回转待核对的站."""
    open_pages = {s: m for s, m in present.items() if s not in res.status}
    backers = {s: m for s, m in open_pages.items() if s not in PASSIVE_SITES}  # 资料被动的站不参与凑一致值
    suspects: dict[str, ActorMetadata] = {}
    for site, meta in open_pages.items():
        a = res.assessments[site]
        if a.evidence is not Evidence.NONE or not a.detail.get(ZERO_OVERLAP) or not meta.name:
            continue
        if not (is_generic_name(meta.name) or is_weak_name(meta.name)):
            continue
        films = refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())
        if len(films.numbers) >= rules.short_name_min_films:
            suspects[site] = meta
    carriers = {  # 经作品核对或主名就是展示名的页
        s: m
        for s, m in open_pages.items()
        if s not in suspects
        and (res.assessments[s].evidence is Evidence.CONFIRMED or (m.name and identity_key(m.name) in display_keys))
    }
    hits: dict[str, str] = {}
    for site, meta in suspects.items():
        if why := body_contradiction(site, meta, backers, rules, carriers):
            hits[site] = why
    held: set[str] = set()
    for site, why in hits.items():
        reason = f"作品零重合, 短名同名的人多, 又与多个独立来源冲突 ({why})"
        if ", " in why:
            _mark_foreign(res, site, f"{reason}: 不是同一人")
        else:
            res.status[site] = SiteStatus.HELD
            res.reasons[site] = f"{reason}: 待核对"
            a = res.assessments[site]
            res.assessments[site] = dataclasses.replace(a, detail={**a.detail, BODY_HELD: True})
            held.add(site)
    return held


def _far_birth_year(
    site: str, meta: ActorMetadata, others: Mapping[str, ActorMetadata], rules: IdentityRules | None
) -> bool:
    """(fork) 页面生日年份与她别的页面一致给出的年份差 ``BIRTHDAY_CONTRADICTION_YEARS`` 年以上."""
    strict = dataclasses.replace(rules or IdentityRules(), birth_year_conflict=BIRTHDAY_CONTRADICTION_YEARS)
    return "生日年份" in body_contradiction(site, meta, others, strict)


def _id_gap_excused(
    site: str,
    meta: ActorMetadata,
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    anchored: Mapping[str, ActorMetadata],
) -> bool:
    """(fork, 用户 12-27: 编号不能是唯一标准) 页面只差一项外部编号时, 页面主名或别名出现在她有作品证据的页上, 或她名下另一页也链着
    同一个编号: 这一项不算反证. 同一套数据的站 (``witness_group``: javstash / stashdb 等) 不能互相作证."""
    from .actor_dup import normalize_id  # noqa: PLC0415  # 成环: aggregate.actor_dup 依赖回本模块

    differ = _differing_ids(site, meta, anchored)
    if len(differ) != 1:
        return False
    key = differ[0]
    value = normalize_id(key, meta.provider_ids.get(key))
    group = witness_group(site)
    others = {s: m for s, m in present.items() if witness_group(s) != group}
    if any(normalize_id(key, m.provider_ids.get(key)) == value for m in others.values()):
        return True
    mine = {identity_key(n) for n in (meta.name, *meta.aliases) if n and not is_generic_name(n)} - {""}
    return any(
        other not in res.status
        and res.assessments[other].evidence is Evidence.CONFIRMED
        and mine & _identity_keys(page)
        for other, page in others.items()
    )


def _id_conflict(site: str, meta: ActorMetadata, anchored: Mapping[str, ActorMetadata]) -> str:
    """(fork) 页面的编号 (``CHECKED_ID_KEYS``) 与另一来源组的已采用页同一键全都不同: 返回该键, 没有返回空串."""
    differ = _differing_ids(site, meta, anchored)
    return differ[0] if differ else ""


def _differing_ids(site: str, meta: ActorMetadata, anchored: Mapping[str, ActorMetadata]) -> list[str]:
    """(fork) 对不上的编号键. minnano 或 wikidata 有一个对得上时, 单是 imdb 不同不算 (imdb 常有重复条目)."""
    from .actor_dup import normalize_id  # noqa: PLC0415  # 成环: aggregate.actor_dup 依赖回本模块

    group = witness_group(site)
    agreed: set[str] = set()
    differ: list[str] = []
    for key in CHECKED_ID_KEYS:
        if (mine := normalize_id(key, meta.provider_ids.get(key))) is None:
            continue
        theirs = {
            value
            for s, m in anchored.items()
            if s != site and witness_group(s) != group and (value := normalize_id(key, m.provider_ids.get(key)))
        }
        if mine in theirs:
            agreed.add(key)
        elif theirs:
            differ.append(key)
    if differ == ["imdb"] and agreed & {"minnano", "wikidata"}:
        return []
    return differ


def _latin_page_backing(
    site: str,
    res: Resolution,
    usable: Mapping[str, ActorMetadata],
    vouchers: Mapping[str, ActorMetadata],
    display_name: str,
    display_keys: set[str],
    rules: IdentityRules,
    anchored: Mapping[str, ActorMetadata],
    placeholders: PlaceholderTable | None,
) -> str:
    """(fork) 罗马字主名的页面 (主名是通用名, 别名不能替它作证) 另要两条独立依据才照用, 返回依据 (没有是空串):

    - 页上的名字与展示名同键 (展示名不是通用名), 再加: 生日与另一来源组的采用页同一天, 或页上给的编号指向她已采用的页;
    - 或 生日同一天, 且作品表与另一来源组里主名就是展示名的页重合 ``CROSS_SITE_MIN_COMMON`` 部以上.

    占位写法的日期不算「同一天」. 有作品反证、生日或身高与多来源一致值冲突、编号 (``CHECKED_ID_KEYS``) 与她已采用页不同的不算."""
    from .actor_dup import normalize_id  # noqa: PLC0415  # 成环: aggregate.actor_dup 依赖回本模块

    meta = usable[site]
    a = res.assessments[site]
    if not meta.name or has_han_or_kana(meta.name) or a.counter or a.detail.get(PAGE_MIXED):
        return ""
    if site in res.far_birthday_sites or not display_name or is_generic_name(display_name):
        return ""
    if body_contradiction(site, meta, {s: m for s, m in usable.items() if s != site}, rules):
        return ""
    group = witness_group(site)
    backers = {s: m for s, m in sorted(vouchers.items()) if s != site and witness_group(s) != group}
    if _id_conflict(site, meta, anchored):
        return ""

    def witnessed(name: str, value: str) -> bool:
        return days_apart(value, value) is not None and not (
            placeholders is not None and placeholders.unwitnessed(name, value)
        )

    day = (meta.birthday or "")[:10]
    same_day = (
        next(
            (s for s, m in backers.items() if (m.birthday or "")[:10] == day and witnessed(s, day)),
            "",
        )
        if witnessed(site, day)
        else ""
    )
    if _identity_keys(meta) & display_keys:
        if same_day:
            return f"页上的名字就是展示名, 生日与 {same_day} 一致"
        for key, raw in sorted(meta.provider_ids.items()):
            if (mine := normalize_id(key, raw)) is None:
                continue
            if key in backers and normalize_id(key, backers[key].provider_ids.get(key)) == mine:
                return f"页上的名字就是展示名, 页上给的 {key} 编号指向她已采用的页"
    if same_day and meta.film_numbers:
        mine_films = {fold_number(n) for n in meta.film_numbers if n}
        for other, page in backers.items():
            if not page.name or identity_key(page.name) not in display_keys:
                continue
            common = len(mine_films & {fold_number(n) for n in page.film_numbers if n})
            if common >= CROSS_SITE_MIN_COMMON:
                return f"生日与 {same_day} 一致, 作品号与 {other} 重合 {common} 部"
    return ""


def _unsettled_verdict(
    site: str,
    meta: ActorMetadata,
    a: Assessment,
    anchored: Mapping[str, ActorMetadata],
    rules: IdentityRules,
    *,
    others_with_profile: Mapping[str, ActorMetadata] | None = None,
    name_linked: bool = True,
    silent: Collection[str] = PASSIVE_SITES,
    shown: str | None = None,
) -> tuple[SourceVerdict, str]:
    """没被采用的来源按新规则处置 (``actor_identity_rules.judge_unsettled_source``): 不是同一人 / 不用不审 / 仍审."""
    others = [s for s, other in anchored.items() if s != site and s not in silent and profile_field_count(other) > 0]
    rivals = [
        s for s in (others_with_profile or {}) if s != site and s not in anchored and s not in PASSIVE_SITES
    ]  # 别的没锚定的页面: 互相报同一个人不算佐证
    return judge_unsettled_source(
        listed=a.listed,
        common=a.common,
        window=a.window,
        library_empty=a.library_empty,
        sole_info_source=not others,
        placeholder_entry=not meta.name or is_anonymous_name(meta.name, rules) or is_placeholder(meta.name),
        rules=rules,
        has_profile=has_real_profile(meta),
        name_linked=name_linked,
        exclusive=not rivals,
        other_pages=any(s != site and s not in silent for s in anchored),
        common_name=bool(shown) and is_generic_name(shown or ""),
    )


BIRTHDAY_CONTRADICTION_YEARS = 5
"""页面生日与更强来源定下的生日年份相差至少这么多年, 页面不是她 (``_apply_birthday_contradiction``)."""


def weak_sites(res: Resolution, usable: Mapping[str, object]) -> set[str]:
    """(fork, 用户 12-21 第 8 项 A) 只靠名字规则采用 (``Evidence.NONE``) 的页面, 在已有作品核对通过 (``CONFIRMED``) 的页面时只用来补展示:
    不往别名、生日、外部编号里写 (名字规则通过的页面, 名字本身已经是她的名字, 不算新别名). 它是唯一来源 (没有别的作品核对通过的页面) 时照旧采用."""
    if not any(a.evidence is Evidence.CONFIRMED and site in usable for site, a in res.assessments.items()):
        return set()
    return {site for site in usable if res.assessments[site].evidence is Evidence.NONE} if usable else set()


def _year(value: object) -> int | None:
    text = str(value or "")
    return int(text[:4]) if len(text) >= 4 and text[:4].isdigit() else None


def _page_name_is_hers(
    site: str,
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    display_name: str | None,
    *,
    aliases: bool = False,
) -> bool:
    """页面主名 / 现名 (``aliases`` 时连同页面别名) 是全名 (太短的、只有名没有姓的不算), 且就是她的展示名, 或另一个作品核对通过的页面的主名 / 别名 (互相印证)."""
    meta = present[site]
    names = (meta.name, meta.current_name, *(meta.aliases if aliases else ()))
    own = {identity_key(n) for n in names if n and not (is_weak_name(n) or is_generic_name(n))}
    hers = {identity_key(display_name)} if display_name else set()
    for other, page in present.items():
        if other != site and other not in res.status and res.assessments[other].evidence is Evidence.CONFIRMED:
            hers.update(identity_key(n) for n in (page.name, page.current_name, *page.aliases) if n)
    return bool((own & hers) - {""})


_NAME_QUALIFIER = re.compile(r"[（(][^（）()]*[）)]\s*$")


def is_namesake_page(page_name: str | None, display_name: str | None) -> bool:
    """(fork) 页面主名带站点用来区分同名者的括号后缀 (``甲（熟女）``), 而展示名没有."""
    return bool(_NAME_QUALIFIER.search(page_name or "")) and not _NAME_QUALIFIER.search(display_name or "")


def _shares_works(
    site: str,
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    sound: Collection[str],
    display_name: str | None,
) -> bool:
    """(fork) 页面作品表与任一个生日对得上、没被排除的页面 (``sound``) 重合 ``CROSS_SITE_MIN_COMMON`` 部以上 (不限来源组): 不因生日判成别人.
    页面主名带站点用来区分同名者的括号后缀 (``甲（熟女）``)、而库里她的影片一部都不在表里的除外: 那是同名的另一位."""
    page = present[site]
    if is_namesake_page(page.name, display_name) and not res.assessments[site].common:
        return False
    mine = {fold_number(n) for n in page.film_numbers if n}
    return any(
        len(mine & {fold_number(n) for n in other.film_numbers if n}) >= CROSS_SITE_MIN_COMMON
        for name, other in present.items()
        if name != site and name in sound and name not in res.status
    )


def _apply_birthday_contradiction(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    evidence: Mapping[str, Evidence],
    display_name: str | None = None,
) -> None:
    """(fork, 用户 12-21 第 8 项 3) 生日反证: 更强来源 (官方档, 或两个以上作品核对通过的独立来源组年份一致) 定下的年份与某页面生日相差 >= ``BIRTHDAY_CONTRADICTION_YEARS`` 年,
    这个页面又没有作品重合、名字也没有互证时, 不是她: 按「不是同一人」处置 (``FOREIGN``). (用户 12-22) 生日普遍不真实, 单凭年份差不否定
    有作品重合或全名互证的页面: 页面照用, 只是它的生日不参与计票 (``far_birthday_sites``). 只有弱来源、定不了年份的不做这一步; 官方档来源自己不被反证.
    只有一个来源组作品核对通过时, 它的年份只用来反证「页面上没有一个她的全名」的页面 (``_page_name_is_hers`` 连别名一起看):
    那样的页面只靠太短的别名 (``可憐``) 连到她, 同名的人多."""
    pages = {site: _year(meta.birthday) for site, meta in present.items() if site not in res.status}
    pages = {site: year for site, year in pages.items() if year is not None}
    official = {year for site, year in pages.items() if tier_rank(None, site) <= OFFICIAL_RANK_MAX}
    strong: int | None = next(iter(official)) if len(official) == 1 else None
    lone: int | None = None
    if strong is None and not official:
        years_of: dict[str, set[int]] = {}
        for site, year in pages.items():
            if evidence.get(site) is Evidence.CONFIRMED:  # 只数作品核对通过的页面: 互相抄的没锚定页面不算「更强来源」
                years_of.setdefault(source_group(site), set()).add(year)
        groups: dict[int, set[str]] = {}
        for group, years in years_of.items():
            if len(years) == 1:  # 组内年份不一致 (抄录站没抄对) 的来源组不算一票
                groups.setdefault(next(iter(years)), set()).add(group)
        backed = [year for year, g in groups.items() if len(g) >= 2]
        strong = backed[0] if len(backed) == 1 else None
        lone = next(iter(groups)) if len(groups) == 1 else None
    res.strong_birth_year = strong
    limit = strong if strong is not None else lone
    if limit is None:
        return
    far: set[str] = set()
    kept_far: set[str] = set()
    sound = {  # (fork) 年份对得上 (或没给生日) 且作品没有反证的页面
        site
        for site in present
        if evidence.get(site) is not Evidence.FOREIGN
        and ((year := pages.get(site)) is None or abs(year - limit) < BIRTHDAY_CONTRADICTION_YEARS)
    }
    for site, year in pages.items():
        if abs(year - limit) >= BIRTHDAY_CONTRADICTION_YEARS and tier_rank(None, site) > OFFICIAL_RANK_MAX:
            a = res.assessments[site]
            # (fork) 带区分后缀又不沾库里影片的是同名另一位: 跨站作品重合放行的也不挡生日反证
            namesake = is_namesake_page(present[site].name, display_name) and not a.common
            if (
                strong is None
                and not namesake
                and (
                    a.evidence is Evidence.CONFIRMED
                    or _page_name_is_hers(site, res, present, display_name, aliases=True)
                )
            ):
                continue
            if not namesake and (
                a.evidence is Evidence.CONFIRMED
                or _page_name_is_hers(site, res, present, display_name)
                or _shares_works(site, res, present, sound, display_name)
            ):
                kept_far.add(site)
                continue
            # (fork, 用户 12-21 第 2 轮) 这个页面的主名 / 现名是另一个人的名字: 别的页面把它列成别名也不写
            far.update(k for n in (present[site].name, present[site].current_name) if n and (k := identity_key(n)))
            res.status[site] = SiteStatus.FOREIGN
            res.reasons[site] = f"页面生日年份 {year} 与更强来源定下的 {limit} 相差 {abs(year - limit)} 年: 不是同一人"
            res.assessments[site] = dataclasses.replace(
                res.assessments[site],
                evidence=Evidence.FOREIGN,
                detail={**res.assessments[site].detail, "birthday_contradiction": limit},
            )
    res.far_birthday_names = frozenset(far)
    res.far_birthday_sites = frozenset(kept_far)


NAMESAKE_BODY_FIELDS: tuple[str, ...] = ("height", "bust", "waist", "hip")
NAMESAKE_BODY_GAP = 3
"""身材项相差不少于这么多 (厘米) 才算对不上 (``_apply_namesake_body``)."""
NAMESAKE_BODY_MIN_FIELDS = 3
"""身高、胸、腰、臀里至少几项对不上 (能比的也就至少这么多项)."""


def is_unnamed_page(meta: ActorMetadata, display_name: str | None, verified: Iterable[ActorMetadata]) -> bool:
    """(fork) 页面的主名、现名、别名里没有一个是她的展示名, 也没有一个是作品核对通过页面的主名 / 现名 (只被别人列成别名不算)."""
    hers = {identity_key(n) for page in verified for n in (page.name, page.current_name) if n}
    hers.add(identity_key(display_name or ""))
    theirs = {identity_key(n) for n in (meta.name, meta.current_name, *meta.aliases) if n}
    return not (theirs & (hers - {""}))


def backed_birthdays(
    verified: Mapping[str, ActorMetadata], is_placeholder_day: Callable[[str, str], bool]
) -> list[str]:
    """(fork) 作品核对通过的页面里至少两个独立来源组写着的完整生日 (占位写法、只有年份 / 年月的不算), 升序."""
    groups: dict[str, set[str]] = {}
    for site, meta in verified.items():
        value = meta.birthday
        if site in PASSIVE_SITES or not value or days_apart(value, value) is None or is_placeholder_day(site, value):
            continue
        groups.setdefault(value[:10], set()).add(source_group(site))
    return sorted(day for day, found in groups.items() if len(found) >= 2)


def is_other_birthday(value: str, settled: str) -> bool:
    """(fork) 两个完整生日相差 ``BIRTHDAY_NEAR_DAYS`` 天以上且月日不同 (月日相同只差年份的当作谎报年龄)."""
    gap = days_apart(value, settled)
    return gap is not None and gap >= BIRTHDAY_NEAR_DAYS and value[5:10] != settled[5:10]


def _body_mismatch(meta: ActorMetadata, verified: Iterable[ActorMetadata]) -> dict[str, list[object]]:
    """(fork) 和**所有**核对通过页面的值都对不上的身材项: 字段 -> ``[页面值, 核对通过页面的各值]``."""
    page = sane_profile(meta)
    others = [sane_profile(m) for m in verified]
    out: dict[str, list[object]] = {}
    for name in NAMESAKE_BODY_FIELDS:
        value = getattr(page, name)
        theirs = sorted({v for m in others if (v := getattr(m, name))})
        if value and theirs and all(abs(value - v) >= NAMESAKE_BODY_GAP for v in theirs):
            out[name] = [value, theirs]
    return out


def _apply_namesake_body(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    display_name: str | None,
    placeholders: PlaceholderTable | None,
    adopted: Collection[str],
) -> None:
    """(fork) 同艺名的另一个人的资料页不用: 页面没有作品证据、没有作品重合, 名字里既没有展示名也没有核对通过页面的主名 / 现名 (只靠它的主名
    被别人列成别名才算有依据), 生日 (完整、非占位) 与核对通过页面两个独立来源组写的同一天差一年以上且月日不同, 身高三围也至少三项都对不上.
    生日普遍不真实 (用户 12-22), 所以生日和身材要同时对不上. 官方档与人工确认过的页面不动."""

    def is_placeholder_day(site: str, day: str) -> bool:
        return placeholders is not None and placeholders.unwitnessed(site, day)

    verified = {
        site: meta
        for site, meta in present.items()
        if site not in res.status and res.assessments[site].evidence is Evidence.CONFIRMED
    }
    settled = backed_birthdays(verified, is_placeholder_day)
    if len(settled) != 1:  # 没有两个来源组写同一天, 或有两个不同的日期都达到两组: 不判
        return
    day = settled[0]
    sound = {
        site
        for site, meta in present.items()
        if res.assessments[site].evidence is not Evidence.FOREIGN
        and not (meta.birthday and is_other_birthday(meta.birthday, day))
    }
    judged: dict[str, dict[str, list[object]]] = {}
    for site, meta in present.items():
        value = meta.birthday
        if (
            site in res.status
            or site in PASSIVE_SITES
            or site in adopted
            or tier_rank(None, site) <= OFFICIAL_RANK_MAX
            or res.assessments[site].evidence is not Evidence.NONE
            or res.assessments[site].detail.get("cross_site_with")  # 经别站作品表放行 / 经作品表认人的留给原有口径
            or res.assessments[site].detail.get("chain_weak")
            or not value
            or is_placeholder_day(site, value)
            or not is_other_birthday(value, day)
            or not is_unnamed_page(meta, display_name, verified.values())
            or _shares_works(site, res, present, sound, display_name)
        ):
            continue
        mismatch = _body_mismatch(meta, verified.values())
        if len(mismatch) >= NAMESAKE_BODY_MIN_FIELDS:
            judged[site] = {"birthday": [value, [day]], **mismatch}
    for site, mismatch in judged.items():  # 判完一起记: 结果与站的处理顺序无关
        differ = "; ".join(
            f"{name} {value} 对 {'/'.join(map(str, cast('list[object]', theirs)))}"
            for name, (value, theirs) in mismatch.items()
        )
        _mark_foreign(
            res,
            site,
            f"页面「{present[site].name}」没有作品证据, 名字里没有她的展示名和核对通过页面的主名, 生日与身材都对不上 ({differ}):"
            " 同艺名的另一个人",
            body_contradiction=mismatch,
        )


def _apply_misfiled_pages(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    display_name: str | None,
    refs: FilmRefs | Mapping[str, FilmRefs],
    placeholders: PlaceholderTable | None,
    adopted: Collection[str],
) -> None:
    """(fork) 按罗马字归页的站, 日文主名没有依据说是她的整页不用 (``name_keyed_pages.misfiled_page``). 人工确认过的页面不动."""
    display_key = identity_key(display_name) if display_name else ""
    checked = {
        site: meta.birthday
        for site, meta in present.items()
        if site not in res.status
        and site not in PASSIVE_SITES
        and (
            res.assessments[site].evidence is Evidence.CONFIRMED
            or (display_key and identity_key(meta.name or "") == display_key)
        )
    }
    for site, meta in present.items():
        if site in res.status or site in adopted:
            continue
        own = {key: is_generic_name(n) for n in (meta.name, meta.current_name) if n and (key := identity_key(n))}
        films = refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())
        credited = {key for key, _ in films.cast_hits}
        named = display_key in own or any(key in credited for key, generic in own.items() if not generic)
        spelled = bool(display_name and meta.name and variant_matches(display_name, meta.name))
        why = misfiled_page(
            site,
            meta,
            hers=named or spelled or _page_name_is_hers(site, res, present, display_name),
            birthdays=checked,
            is_placeholder=lambda s, day: placeholders is not None and placeholders.unwitnessed(s, day),  # (fork)
            group_of=source_group,
            own_film=(
                res.assessments[site].common > 0
                # 她的影片名单写过页面主名, 页面作品表又和她核对通过的页面重合: 同样认得出是本人
                or (bool(own.keys() & dict(films.cast_listed).keys()) and _shares_verified_works(site, res, present))
            )
            and not films.excluded_ids,
        )
        if why is not None:
            res.status[site] = SiteStatus.UNUSED
            res.reasons[site] = why
            a = res.assessments[site]
            res.assessments[site] = dataclasses.replace(
                a, evidence=Evidence.NONE, detail={**a.detail, "misfiled_page": meta.name}
            )


def _shares_verified_works(site: str, res: Resolution, present: Mapping[str, ActorMetadata]) -> bool:
    """(fork) 页面作品表与另一来源组里核对通过、不按名字归页的页面重合 ``CROSS_SITE_MIN_COMMON`` 部以上: 认得出是本人的作品表."""
    mine = {fold_number(n) for n in present[site].film_numbers if n}
    return any(
        other not in res.status
        and other not in NAME_KEYED_SITES
        and other not in PASSIVE_SITES
        and source_group(other) != source_group(site)
        and res.assessments[other].evidence is Evidence.CONFIRMED
        and len(mine & {fold_number(n) for n in page.film_numbers if n}) >= CROSS_SITE_MIN_COMMON
        for other, page in present.items()
    )


def _apply_two_people_pages(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    display_name: str | None,
    two_people: Mapping[str, str],
    adopted: Collection[str],
) -> None:
    """(fork) 一页混着两个人、主名又不是她 (别的核对通过的页面没列着它) 的不用: 名字与资料分不清是谁的. 人工确认过的页面不动."""
    for site, other in two_people.items():
        a = res.assessments.get(site)
        if a is None or site in res.status or site in adopted:
            continue
        if _page_name_is_hers(site, res, present, display_name):
            continue
        res.status[site] = SiteStatus.UNUSED
        res.reasons[site] = (
            f"页面主名「{present[site].name}」是库里「{other}」的名字, 作品表里两人的片都有, 别的站给两人各立一页: 这一页混着两个人, 不用"
        )
        res.assessments[site] = dataclasses.replace(a, evidence=Evidence.NONE, detail={**a.detail, "two_people": other})


def _mark_foreign(res: Resolution, site: str, reason: str, **detail: object) -> None:
    res.status[site] = SiteStatus.FOREIGN
    res.reasons[site] = reason
    a = res.assessments[site]
    res.assessments[site] = dataclasses.replace(a, evidence=Evidence.FOREIGN, detail={**a.detail, **detail})


_ADULT_WORK = re.compile(
    r"AV|アダルト|ポルノ|porn|adult|セクシー女優|ストリッパー|風俗|ピンク|グラビア|gravure|着エロ|ヌード|erotic",
    re.IGNORECASE,
)
_OTHER_WORK = re.compile(
    r"アイドル|歌手|声優|シンガー|ミュージシャン|\b(?:idol|singer|musician|rapper)\b", re.IGNORECASE
)
_AV_DEBUT = re.compile(r"(\d{4})年(?:(\d{1,2})月)?[^。\n]{0,45}?AVデビュー")
PREDEBUT_YEARS = 2
"""页面最早的作品比她出道早这么多年以上才算混了别人的作品 (出道前后的合集、改名另计)."""


def _apply_occupation(res: Resolution, present: Mapping[str, ActorMetadata], display_name: str | None) -> None:
    """(fork, 用户 12-22) 维基页写明的职业是歌手 / 偶像, 通篇没有影片演员一类的职业, 又没有作品佐证: 只是同名的另一个人.
    主名就是她的展示名且不是太短的名字时不判 (全名对上, 职业可能只是没写全). 同一条目的 wikidata 页一并处置."""
    page = present.get("wikipedia")
    if page is None or "wikipedia" in res.status or res.assessments["wikipedia"].evidence is not Evidence.NONE:
        return
    if display_name and not is_weak_name(display_name) and identity_key(page.name or "") == identity_key(display_name):
        return
    text = unicodedata.normalize("NFKC", f"{page.tagline or ''}\n{page.overview or ''}")
    if _ADULT_WORK.search(text) or not (found := _OTHER_WORK.search(text)):
        return
    entry = page.provider_ids.get("wikidata")
    for site in ("wikipedia", "wikidata"):
        meta = present.get(site)
        if meta is None or site in res.status or res.assessments[site].evidence is not Evidence.NONE:
            continue
        if site == "wikipedia" or (entry and meta.provider_ids.get("wikidata") == entry):
            _mark_foreign(
                res,
                site,
                f"维基页「{page.name}」的职业是「{found.group(0)}」, 不是影片演员, 没有作品佐证: 同名的另一个人",
                occupation=found.group(0),
            )


def _mark_predebut_pages(res: Resolution, present: Mapping[str, ActorMetadata], display_name: str | None) -> None:
    """(fork, 用户 12-22) 她自己的维基页写着 AV 出道年月, 而另一页最早的作品比它早 ``PREDEBUT_YEARS`` 年以上、主名不是她、
    也没有别的来源提到这个主名: 这一页混了别人的作品 (``PAGE_MIXED``), 它独家列的别名不能算她的. 只看快照, 与库里影片挂在谁名下无关."""
    wiki = present.get("wikipedia")
    own = identity_key(display_name or "")
    if wiki is None or not own or identity_key(wiki.name or "") != own:
        return
    found = [(int(y), int(m or 12)) for y, m in _AV_DEBUT.findall(unicodedata.normalize("NFKC", wiki.overview or ""))]
    if not found:
        return
    year, month = min(found)
    limit = f"{year - PREDEBUT_YEARS:04d}-{month:02d}-01"
    for site, meta in present.items():
        a = res.assessments[site]
        key = identity_key(meta.name or "")
        if a.evidence is not Evidence.CONFIRMED or not meta.films_oldest or meta.films_oldest >= limit:
            continue
        others = {
            identity_key(n) for s, m in present.items() if s != site for n in (m.name, m.current_name, *m.aliases) if n
        }
        if key and key != own and key not in others:
            res.assessments[site] = dataclasses.replace(
                a, detail={**a.detail, PAGE_MIXED: True, "debut": f"{year}-{month:02d}"}
            )
            names = [n for n in (meta.name, meta.current_name, *meta.aliases) if n and identity_key(n) not in others]
            res.predebut_names = (*res.predebut_names, *(n for n in names if identity_key(n) != own))


def _apply_alias_only_contradiction(res: Resolution, present: Mapping[str, ActorMetadata]) -> None:
    """(fork, 用户 12-22) 页面只靠它列的某个别名对上影片署名 (作品表没重合), 主名没有别的独立来源的页面当主名 / 现名, 而主名就是那个署名的核对通过页面
    生日都与它差 >= ``BIRTHDAY_CONTRADICTION_YEARS`` 年: 是把这个名字列成别名的另一个人."""
    judged: list[ActorMetadata] = []
    for site, meta in present.items():
        a = res.assessments[site]
        cast_key = identity_key(str(a.detail.get("cast_name") or ""))
        own = {k for n in (meta.name, meta.current_name) if n and (k := identity_key(n))}
        year = _year(meta.birthday)
        if site in res.status or not cast_key or not own or cast_key in own or year is None:
            continue
        others = {s: m for s, m in present.items() if s != site and s not in res.status}
        group = source_group(site)
        # (fork) 汉字 / 假名主名要别的独立来源当主名 / 现名才算支持: 混了两个人的页面会把两个名字互相列成别名.
        # 罗马字主名只是读音, 别的页面列成别名就算
        romanized = not has_han_or_kana(meta.name or "")
        if any(
            identity_key(n) in own
            for s, m in others.items()
            if romanized or source_group(s) != group
            for n in (m.name, m.current_name, *(m.aliases if romanized else ()))
            if n
        ):
            continue
        years = {
            y
            for s, m in others.items()
            if res.assessments[s].evidence is Evidence.CONFIRMED
            and identity_key(m.name or "") == cast_key
            and (y := _year(m.birthday)) is not None
        }
        if years and all(abs(y - year) >= BIRTHDAY_CONTRADICTION_YEARS for y in years):
            _mark_foreign(
                res,
                site,
                f"页面主名「{meta.name}」没有别的来源提到, 只有页面别名对上影片署名, 生日年份 {year} 又与主名就是这个署名的页面"
                f" ({', '.join(map(str, sorted(years)))}) 相差太多: 不是同一人",
                alias_only_contradiction=sorted(years),
            )
            judged.append(meta)
    # (fork) 同一个错人常还有一页罗马字主名的: 生日和刚判掉的那页同一天、又列着它的主名, 本页也只靠别名对上署名 -> 同一个人
    for site, meta in present.items():
        a = res.assessments[site]
        cast_key = identity_key(str(a.detail.get("cast_name") or ""))
        if site in res.status or not cast_key or not meta.birthday or has_han_or_kana(meta.name or ""):
            continue
        if cast_key == identity_key(meta.name or ""):
            continue
        listed = _identity_keys(meta)
        if twin := next(
            (p for p in judged if p.birthday == meta.birthday and identity_key(p.name or "") in listed), None
        ):
            _mark_foreign(
                res,
                site,
                f"页面只靠别名对上影片署名, 生日与已判为另一个人的页面「{twin.name}」同一天、别名也列着它: 是同一个错人",
                alias_only_twin=twin.name,
            )


def _apply_namesake_page(
    res: Resolution,
    present: Mapping[str, ActorMetadata],
    display_name: str | None,
    refs: FilmRefs | Mapping[str, FilmRefs],
) -> None:
    """(fork, 用户 12-22) 展示名太短、同名的人多时: 作品表完整的页面零重合, 库里她的影片又都早于这一页最早的作品,
    而另一个同名页面的作品表列着她的影片 —— 这一页是同名的另一个人."""
    if not display_name or not is_weak_name(display_name):
        return
    own_key = identity_key(display_name)
    listing = {
        s
        for s, m in present.items()
        if s not in res.status
        and identity_key(m.name or "") == own_key
        and res.assessments[s].evidence is Evidence.CONFIRMED
        and res.assessments[s].detail.get("matched_numbers")
    }
    for site, meta in present.items():
        a = res.assessments[site]
        if site in res.status or a.evidence is not Evidence.NONE or not a.listed or not listing - {site}:
            continue
        dates = (refs if isinstance(refs, FilmRefs) else refs.get(site, FilmRefs())).dates
        if (
            meta.films_complete
            and meta.films_oldest
            and identity_key(meta.name or "") == own_key
            and dates
            and max(dates) < meta.films_oldest
        ):
            _mark_foreign(
                res,
                site,
                f"页面作品表完整、最早 {meta.films_oldest}, 库里她的影片都更早且一部都不在表里;"
                f" 同名的另一页 ({', '.join(sorted(listing))}) 列着她的影片: 是同名的另一个人",
                namesake_page=True,
            )


def demote_birthdays(
    usable: Mapping[str, ActorMetadata],
    library: Mapping[str, LibraryValue] | None,
    res: Resolution,
    placeholders: PlaceholderTable | None,
    written: Mapping[str, str | None] | None = None,
) -> tuple[dict[str, ActorMetadata], Mapping[str, LibraryValue] | None]:
    """计票用的站点结果: 命中该站占位写法的生日降精度 (整个月日是占位 -> 年份; 只有日是占位 -> 年月); 站点原始结果不动.

    库内的完整生日 (多源核对 / 人工审定采用过的) 若与某个站本次给出、且被判为占位的原值相同, 同样降精度: 它是靠几个抄占位的站「一致」采用的,
    不能当确切日期. 降精度的站记进 ``res.birthday_demoted`` (站点 -> (原值, 降精度后的值)); 没有占位表时原样返回."""
    voting = dict(usable)
    demoted_values: dict[str, str] = {}
    # (fork) 单一来源的 1 月 1 日与占位一样只算到年份
    # ``written`` (fork): 各页面上写的生日, 不计票的页 (弱页面、被动站) 写着同一天也算另一个来源
    for site, value in lone_new_year(written or {s: m.birthday for s, m in usable.items()}, source_group).items():
        if site in usable and usable[site].birthday == value:
            reduced = new_year_reduced(value)
            voting[site] = usable[site].model_copy(update={"birthday": reduced})
            res.birthday_demoted[site] = (value, reduced)
            demoted_values[value] = reduced
    if not placeholders:
        return voting, _demoted_library(library, demoted_values)
    for site, meta in voting.items():
        value = meta.birthday
        if not value:
            continue
        reduced = placeholders.demote(site, value)
        if reduced is not None and reduced != value:
            voting[site] = meta.model_copy(update={"birthday": reduced})
            res.birthday_demoted[site] = (value, reduced)
            demoted_values[value] = reduced
    slipped = slipped_placeholders(
        {site: meta.birthday for site, meta in usable.items()},
        res.birthday_demoted,
        source_group,
        {site for site, found in res.assessments.items() if found.evidence is Evidence.CONFIRMED},
    )
    for site, (value, reduced) in slipped.items():  # (fork)
        voting[site] = usable[site].model_copy(update={"birthday": reduced})
        res.birthday_demoted[site] = (value, reduced)
        demoted_values.setdefault(value, reduced)
    return voting, _demoted_library(library, demoted_values)


def _demoted_library(
    library: Mapping[str, LibraryValue] | None, demoted_values: Mapping[str, str]
) -> Mapping[str, LibraryValue] | None:
    """(fork) 库内生日与本次降了精度的原值相同时一起降."""
    lib = (library or {}).get("birthday")
    if lib is None or str(lib.value) not in demoted_values:
        return library
    return {**(library or {}), "birthday": LibraryValue(demoted_values[str(lib.value)], lib.origin)}


_LATIN_TOKEN_RE = re.compile(r"[a-z0-9]+")


def identity_key(name: str) -> str:
    """名字的身份比对键: 含汉字假名的按 ``match_key``; 拉丁字母名按词序无关 (``Yomogi Mochino`` 与 ``Mochino Yomogi`` 同键); 其它为空."""
    if has_han_or_kana(name):
        return match_key(name)
    tokens = _LATIN_TOKEN_RE.findall(unicodedata.normalize("NFKC", name).casefold())
    return "~" + " ".join(sorted(tokens)) if tokens else ""


def _identity_keys(meta: ActorMetadata) -> set[str]:
    return {key for n in (meta.name, *meta.aliases) if n and (key := identity_key(n))}


def _main_name_isolated(
    site: str, results: Mapping[str, ActorMetadata], display_keys: set[str], known: Mapping[str, frozenset[str]]
) -> bool:
    """只看页面主名 (不看别名): 不是展示名、不是可信的已有别名、也没有别的独立来源提到.

    比 ``_name_isolated`` 严: 整条丢弃 (``SUSPECT``) 要看全部名字 (改名后页面别名里常有旧名), 而采纳页面别名之前要求主名本身有人佐证.
    """
    meta = results[site]
    if not meta.name:
        return False
    key = identity_key(meta.name)
    if key in display_keys:
        return False
    group = source_group(site)
    if key in known and _trusted(key, known[key], group):
        return False
    return not any(key in _identity_keys(other) for s, other in results.items() if source_group(s) != group)


class PriorVerdict(NamedTuple):
    """某站上一次的身份判定 (``actor_identity_records`` 的一行): 状态、证据、被判定快照的取得时间."""

    status: str
    evidence: str
    snapshot_fetched_at: str | None


def prior_anchor_eligible(meta: ActorMetadata, verdict: PriorVerdict | None) -> bool:
    """这份存着的快照有没有资格当锚: 有判定记录 (取得时间对得上)、判定为采用, 且身份不是未核对."""
    return (
        verdict is not None
        and verdict.status == SiteStatus.ACCEPTED.value
        and verdict.snapshot_fetched_at == meta.fetched_at
        and not meta.identity_unchecked
    )


def prior_anchor_sites(
    stored: Mapping[str, ActorMetadata],
    display_name: str,
    verdicts: Mapping[str, PriorVerdict],
    refs: Mapping[str, FilmRefs] | None = None,
) -> frozenset[str]:
    """存着的快照里能当锚的站 (本次不在场时用, 见 ``resolve_site_results`` 的 ``prior_anchors``).

    要有这份快照的判定记录 (取得时间对得上), 判定为采用 (同名异人的 ``foreign``、未采用的 ``held`` 都不算),
    且作品核对通过或页面主名就是展示名 (fork: 通用名主名不算, 同 ``resolve_site_results``); 快照带 ``_stale`` (这次没取到) 不影响.
    ``refs`` 给了某站的影片比对依据时, 「作品核对通过」按当前库里影片对这份快照重算, 不沿用上次的判定 (上次靠错挂的片
    判过通过、之后一直不在场的站不能一直作证); 重算不通过 (含零重合) 就只剩「页面主名是展示名」这一条路.
    """
    key = identity_key(display_name) if display_name else ""
    out: set[str] = set()
    for site, meta in stored.items():
        verdict = verdicts.get(site)
        if verdict is None or not prior_anchor_eligible(meta, verdict):
            continue
        named = bool(key and meta.name and identity_key(meta.name) == key and not is_generic_name(meta.name))
        if refs is not None and site in refs:
            confirmed = assess_film_overlap(meta, refs[site]).evidence is Evidence.CONFIRMED
        else:
            confirmed = verdict.evidence == Evidence.CONFIRMED.value
        if confirmed or named:
            out.add(site)
    return frozenset(out)


def known_name_origins(
    aliases: Iterable[str], stored: Mapping[str, ActorMetadata], *, nfo_only: Collection[str] = ()
) -> dict[str, frozenset[str]]:
    """库里的别名 -> 上次存下的站点结果 (``Actor.raw``) 里列过它的站点; 没有站点列过的 (手工、合并) 为空集.
    ``nfo_only`` 是只有旧 NFO 写过的别名: 没有站点列过的不进结果 (旧 NFO 不当身份佐证)."""
    origins = {
        alias: frozenset(site for site, meta in stored.items() if identity_key(alias) in _identity_keys(meta))
        for alias in aliases
    }
    return {alias: origin for alias, origin in origins.items() if origin or alias not in nfo_only}


def _main_name_known(
    site: str, meta: ActorMetadata, display_keys: set[str], known: Mapping[str, frozenset[str]]
) -> bool:
    """页面主名是库里的展示名, 或可信的已有别名 (fork: 通用名别名不算, 见 ``is_generic_name``)."""
    if not meta.name:
        return False
    key = identity_key(meta.name)
    return key in display_keys or (
        key in known and _trusted(key, known[key], source_group(site)) and not is_generic_name(meta.name)
    )


def _trusted(key: str, origin: frozenset[str], group: str) -> bool:
    """库里的别名可信: 没有站点记录过它, 或记录过它的站里有别的独立来源的站."""
    return not origin or any(source_group(o) != group for o in origin)


def _full_name_linked(
    site: str, meta: ActorMetadata, display_keys: set[str], known: Mapping[str, frozenset[str]]
) -> bool:
    """(fork) 页面的主名或别名与展示名 / 可信别名完全相等, 且这个名字不是通用名 (``is_generic_name``)."""
    group = source_group(site)
    return any(
        not is_generic_name(key) and (key in display_keys or (key in known and _trusted(key, known[key], group)))
        for key in _identity_keys(meta)
    )


def _alias_supported(
    site: str, meta: ActorMetadata, display_keys: set[str], known: Mapping[str, frozenset[str]]
) -> bool:
    """页面上有名字 (主名之外的别名) 是库里的展示名, 或可信的已有别名."""
    page = _identity_keys(meta)
    group = source_group(site)
    return bool(page & display_keys) or any(
        key in page and _trusted(key, origin, group) for key, origin in known.items()
    )


def _name_isolated(
    site: str,
    results: Mapping[str, ActorMetadata],
    display_keys: set[str],
    known: Mapping[str, frozenset[str]],
    counter_sites: Collection[str] = (),
) -> bool:
    """页面上的名字 (主名与全部别名) 里没有一个是库里的展示名、可信的已有别名, 也没有一个被别的独立来源提到.

    已有别名可信 = 没有站点记录过它, 或记录过它的站里有别的独立来源的站. 有反证的站 (``counter_sites``) 不能靠别名撑着, 只看主名.
    """
    if site in counter_sites:
        return _main_name_isolated(site, results, display_keys, known)
    meta = results[site]
    if not meta.name:
        return False
    page = _identity_keys(meta)
    if page & display_keys:
        return False
    group = source_group(site)
    if any(key in page and _trusted(key, origin, group) for key, origin in known.items()):
        return False
    return not any(page & _identity_keys(other) for s, other in results.items() if source_group(s) != group)


def cast_list_keys(snapshots: Mapping[str, object]) -> list[frozenset[str]]:
    """影片 ``raw`` 里各来源快照的出演名单 (``raw[site].actors``) 的名字比对键, 每个快照一份; 旧 NFO (``local_nfo``) 不算."""
    out: list[frozenset[str]] = []
    for site, snap in snapshots.items():
        if site == SiteName.LOCAL_NFO.value or not isinstance(snap, Mapping):
            continue
        entries = snap.get("actors")
        if not isinstance(entries, list):
            continue
        keys = {
            match_key(entry["name"])
            for entry in entries
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str) and entry["name"]
        }
        if keys:
            out.append(frozenset(keys))
    return out


def listed_apart(cast_lists: Iterable[frozenset[str]], keys_a: Iterable[str], keys_b: Iterable[str]) -> bool:
    """有一份出演名单 (同一来源快照) 同时含 A 的名字与 B 的名字, 且是两个不同的条目: 两人必是不同的人.

    双方共用的名字 (别名撞名) 两边都不算, 免得只列了其中一人也被当成两人.
    """
    a, b = set(keys_a), set(keys_b)
    only_a, only_b = a - b, b - a
    return any(cast & only_a and cast & only_b for cast in cast_lists)


def page_entity_names(meta: ActorMetadata, all_results: Iterable[ActorMetadata] = ()) -> list[str]:
    """页面上拿来找库里「页面那位」(同一人的实体) 的名字: 主名与最新艺名, 加含汉字假名的别名.

    别名的比对键至少 ``MIN_ALIAS_KEY_LEN`` 个字符, 或至少两个站的页面都提到; 只含拉丁字母的名字 (各站都带的读音罗马字) 不参与.
    刮削与存量核对脚本共用这一份.
    """
    others = [other for other in all_results if other is not meta]
    names = [name.strip() for name in (meta.name, meta.current_name) if name and name.strip() and has_han_or_kana(name)]
    for alias in meta.aliases:
        alias = alias.strip()
        if not alias or not has_han_or_kana(alias):
            continue
        key = match_key(alias)
        if len(key) >= MIN_ALIAS_KEY_LEN or any(key in _name_keys(other) for other in others):
            names.append(alias)
    return list(dict.fromkeys(names))


def is_verified_spelling(name: str, verified: Iterable[str]) -> bool:
    """(fork, 用户 12-21 第 2 轮) ``name`` 是她已证实的某个名字本身, 或它的假名 / 罗马字写法 (``utils/name_variants.variant_matches``)."""
    key = identity_key(name)
    return any((bool(key) and identity_key(v) == key) or bool(variant_matches(name, v)) for v in verified)


def far_birthday_name(name: str, resolution: Resolution) -> bool:
    """(fork, 用户 12-21 第 2 轮) ``name`` 是生日与强来源差 5 年以上的页面的主名 (另一个人), 又不是她已证实名字的写法: 不写进别名."""
    key = identity_key(name)
    return (
        bool(key) and key in resolution.far_birthday_names and not is_verified_spelling(name, resolution.verified_names)
    )


def merge_actor_checked(
    results: Mapping[str, ActorMetadata | None],
    resolution: Resolution,
    *,
    profile_sites: Sequence[str],
    image_sites: Sequence[str],
    stored_bust: int | None = None,
) -> AggregatedActor:
    """核对之后的合并: 只合并 ``resolution.kept`` 里的站; 生日与身材按计票结果取 (冲突的字段留空, 由调用方保留库内值).

    ``stored_bust`` (fork) 是胸围冲突时调用方会保留的库内值: 罩杯照它配.

    被丢弃的站 (作品零重合、疑似错人) 的原始结果照常写进 ``raw`` (原始数据不因判定而删改), 只是不影响任何字段; 判定另存 (``actor_identity_records``).
    """
    kept = dict(resolution.kept)
    weak = weak_sites(resolution, kept)
    profiles = dict(kept)
    for site in weak:  # (fork, 用户 12-21 第 8 项) 只凭名字规则采用的页面只补展示: 不写生日 / 外部编号 (别名照写, 见下)
        kept[site] = kept[site].model_copy(update={"birthday": None, "provider_ids": {}})
    for site, meta in kept.items():  # (fork)
        kept[site] = sane_profile(meta)
    for site in kept:  # (fork) 罗马字只填空页只新写本站编号: 页上的第三方链接常是同名的别人; 库里已有的不受影响
        a = resolution.assessments.get(site)
        if a is not None and a.detail.get(NAME_BACKED):
            own = {k: v for k, v in kept[site].provider_ids.items() if k == site}
            kept[site] = kept[site].model_copy(update={"provider_ids": own})
    fill = resolution.fill_only_sites  # (fork) 只填空的页排最后: 正常来源的值 (和新图) 先到
    sites_profile = sorted((s for s in profile_sites if s in kept), key=lambda s: s in fill)
    sites_image = [s for s in image_sites if s in kept and not (s in fill and s in sites_profile)]
    out = merge_actor_metadata(
        cast("Mapping[SiteName, ActorMetadata | None]", kept),
        profile_sites=cast("list[SiteName]", sites_profile),
        image_sites=cast("list[SiteName]", sites_image),
    )
    skip_thin_minnano(out, kept, sites_profile)  # (fork)
    prefer_wiki_overview(out, {site: kept[site] for site in sites_profile if site not in fill})  # (fork)

    for site, meta in profiles.items():  # (fork) 原始数据不因判定 / 换算而删改: 快照照旧记页面原值
        if site in out.raw and kept[site] != meta:
            changed = {"birthplace", "provider_ids", *PROFILE_KEYS}
            out.raw[site] = {**out.raw[site], **meta.model_dump(include=changed)}

    for name in VOTE_FIELDS:
        setattr(out, name, None)
        out.field_sources.pop(name, None)
        out.field_sources.pop(basis_key(name), None)
    for name, vote in resolution.votes.items():
        if not vote.conflict and vote.winner_site != LIBRARY_SITE:  # 库内值胜出: 留空, 由调用方保留库内值
            setattr(out, name, vote.winner)
            if vote.winner_site:
                out.field_sources[name] = vote.winner_site
                if vote.groups >= 2 and not vote.tiebreak:
                    # 多个独立来源给出同一个值: 记「多源核对采用」, 之后这个库内值才算一票 (aggregate.actor_basis)
                    out.field_sources[basis_key(name)] = encode_basis(
                        KIND_MULTI, vote.winner_site, vote.winner, vote.groups
                    )
    cups = drop_lone_stash_box(kept)  # (fork) 罩杯按胸围换站时同样不取单独的 stash-box 值
    bust = resolution.votes.get("bust")
    if bust is not None and bust.whole_set:  # (fork) 整套的罩杯在写这一整套的站里取
        pick_set_cup(out, cups, bust.whole_set, group_of=source_group)
    else:
        pair_cup_with_bust(  # (fork)
            out,
            cups,
            sites_profile,
            bust=bust.winner if bust is not None and not bust.conflict else stored_bust,
            tolerance=NUMERIC_TOLERANCE["bust"],
            group_of=source_group,
        )

    # (fork) 罩杯不计票, 上面按来源顺序取到的单独 stash-box 值在这里清掉 (库里已存的值不动)
    if (source := out.field_sources.get("cup")) in STASH_BOX_SITES and cups[source].cup is None:
        out.cup = None
        out.field_sources.pop("cup")
    aliases: list[str] = []
    # (fork, 用户 12-21 第 2 轮) 采用的页面的名字照写 (名字规则采用的页面给的读音、旧名多半只有它有, 不要求第二个来源组印证);
    # 生日与强来源差 5 年以上的页面的主名是另一个人的名字, 别的页面列着也不写 (她已证实名字的写法除外)
    for site in sites_profile:
        meta = kept[site]
        a = resolution.assessments.get(site)
        if a is not None and a.detail.get(NAME_BACKED):
            continue  # (fork) 罗马字页认回来只为编号与资料空位, 不往别名里添 (页上的别名常混着单个名字)
        for alias in [*clean_actor_aliases(meta.name or ""), *meta.aliases]:
            if alias in aliases or far_birthday_name(alias, resolution):
                continue
            aliases.append(alias)
    out.aliases = aliases
    for site in kept:
        if site in out.raw and out.raw[site].get("identity_unchecked"):
            out.raw[site] = {**out.raw[site], "identity_unchecked": False}
    for site, meta in results.items():
        if meta is None or site in out.raw:
            continue
        if resolution.status.get(site) in (SiteStatus.UNCHECKED, SiteStatus.HELD):
            meta = meta.model_copy(update={"identity_unchecked": True})
        if site in resolution.status or site in kept:
            out.raw[site] = meta.model_dump(exclude_none=False)
    return out
