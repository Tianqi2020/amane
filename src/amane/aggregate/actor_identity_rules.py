"""演员身份核对的补充规则 (纯函数, 无 I/O): 性别推断、单一来源的处置、虚拟人物与匿名占位名的识别.

阈值与站点清单都集中在 ``IdentityRules`` (默认值与 ``ActorScrapingConfig`` 里 ``identity_*`` 设置一致, 由调用方从配置构造).

1. **性别推断** (``infer_gender``): 性别未知时, 不能因为「站点没被采用 -> 没有性别 -> 站点不被采用」一直卡住. 下列任一成立就判为女性并记依据:
   DMM 女优编号对得上 (``dmm_actress_id``); 官方影片页的出演者栏列了她 (``official_cast``); 只收女演员的资料站用作品对上身份 (``female_only_site``);
   (fork) 只收女演员的站在她的影片出演栏列了她 (``female_only_cast``), 且没有变性 / 伪娘信号.
   只是同名、没有作品证据的不算. JavLibrary 的演员栏只列女演员, 但 TS / 伪娘也会列进去, 所以它只算
   参考 (``javlibrary_cast``), (fork) 不再单凭它判女性; 有变性 / 伪娘标记 (confirmed / suspected) 或影片带官方类型标签 (``ts_genres``) 时说明里点明.
2. **单一来源的处置** (``judge_unsettled_source``): 作用于没有作品证据、本来要进审核的来源.
   只给标题的页面与库里窗口内的影片一部都对不上 -> 不采用, 进审核 (不判不是同一人); 它是这个人唯一的信息来源、不是占位 (占位 = 名字是占位名, 或没有资料项、
   没有头像、也没有作品表)、没有别的来源冲突时采用 (``USE``, 依据记进身份记录, 与别的来源冲突由逐字段计票处理; 用户 12-27), 不要求作品对得上、
   资料多少; 别的没有作品表的页面不用也不进审核. 单一来源有作品对得上 (哪怕 1 部) 就已是作品证据 ``CONFIRMED``, 在 ``resolve_site_results`` 里直接采用
   (依据记进身份记录; 与别的来源冲突由逐字段计票转人工审), 不经过这里.
3. **虚拟人物** (``is_virtual_work`` / ``is_virtual_actor``): AI 作品的虚拟人设. 依据是官方类型标签、片商 / 厂牌、标题关键词 (都可配置, 不写死番号).
4. **匿名占位名** (``is_anonymous_name``): 「N・Yさん」「Aさん」这类首字母加「さん」的写法不是可识别的名字.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from ..enums import ActorGender

if TYPE_CHECKING:
    from ..config.manager import ActorScrapingConfig

__all__ = [
    "AUTO_VIRTUAL_SOURCE",
    "DEFAULT_FEMALE_ONLY_SITES",
    "FEMALE_CAST_EVIDENCE",
    "GenderSignals",
    "GenderVerdict",
    "IdentityRules",
    "SourceVerdict",
    "decide_virtual_gender",
    "has_real_profile",
    "infer_gender",
    "is_anonymous_name",
    "is_virtual_actor",
    "is_virtual_actor_signals",
    "is_virtual_work",
    "judge_unsettled_source",
    "profile_field_count",
]

DEFAULT_FEMALE_ONLY_SITES: tuple[str, ...] = (
    "javdatabase",
    "avwiki_perfect",
    "sougouwiki",
    "gfriends",
    "av_league",
    "minnano",
)
"""只收录女演员的资料站 (minnano 的演员库也只收女优 / 男优分开列, 这里按女优站用; 可在设置里改)."""

DEFAULT_TS_GENRES: tuple[str, ...] = (
    "ニューハーフ",
    "男の娘",
    "女装",
    "TS",
    "シーメール",
    "変性",
    "人妖",
    "伪娘",
    "变性",
)
DEFAULT_VIRTUAL_GENRES: tuple[str, ...] = ("AI生成", "AI作品", "AI", "生成AI", "AI美女", "AIグラビア")
DEFAULT_ANONYMOUS_PATTERNS: tuple[str, ...] = (
    r"^[A-Za-zＡ-Ｚａ-ｚ](?:[・.．･\s]?[A-Za-zＡ-Ｚａ-ｚ]){0,3}[・.．･]?\s*(?:さん|サン|ちゃん|君|くん)$",
)


MIN_TITLE_ONLY_REVIEW_FILMS = 3
"""只靠标题比对的站点 (``judge_unsettled_source``): 窗口内库里至少这么多部一部都对不上就不采用, 进审核 (零重合不判不是同一人, 用户 12-27)."""


@dataclass(frozen=True)
class IdentityRules:
    """身份核对的可配置规则 (设置 ``actor_scraping.identity_*``)."""

    foreign_conflict_ratio: float = 0.25
    """(fork, 用户 12-21) 页面作品表里库里有完整官方名单的影片 (可核对片) 中, 官方名单列的是别的演员的片数占比超过它, 就判页面不是同一人."""
    foreign_min_conflicts: int = 2
    """冲突片数至少这么多才判不是同一人 (只有 1 部冲突样本太小, 只记进身份记录)."""
    short_name_min_films: int = 2
    birth_year_conflict: int = 1
    """(fork) 页面生日年份与多来源一致值差到这么多年算冲突 (``actor_identity._body_contradiction``)."""
    height_conflict_cm: int = 4
    """(fork) 页面身高与多来源一致值差到这么多厘米算冲突."""
    female_only_sites: frozenset[str] = frozenset(DEFAULT_FEMALE_ONLY_SITES)
    ts_genres: tuple[str, ...] = DEFAULT_TS_GENRES
    """官方类型标签: 影片带这些标签时, 只凭 JavLibrary 演员栏不判女性."""
    virtual_genres: tuple[str, ...] = DEFAULT_VIRTUAL_GENRES
    virtual_makers: tuple[str, ...] = ()
    virtual_title_keywords: tuple[str, ...] = ("AI生成", "AIが", "AI美女", "AIグラビア", "生成AI")
    virtual_keyword_min_films: int = 2
    """只靠标题关键词判 AI 作品时, 至少要有几部影片命中 (有官方类型标签 / 片商命中的影片不受此限)."""
    anonymous_patterns: tuple[str, ...] = DEFAULT_ANONYMOUS_PATTERNS
    official_extra_min_groups: int = 2
    """库里有、官方名单没有的演员, 至少被这么多个非官方独立来源组列出才保留."""
    name_link_min: int = 2
    """(fork) 页面上展示名以外的名字与展示名的联系够这么多处才照用 (``actor_identity._apply_name_links``)."""

    @classmethod
    def from_config(cls, cfg: ActorScrapingConfig) -> IdentityRules:
        return cls(
            foreign_conflict_ratio=cfg.identity_foreign_conflict_ratio,
            short_name_min_films=cfg.identity_short_name_min_films,
            birth_year_conflict=cfg.identity_birth_year_conflict,
            height_conflict_cm=cfg.identity_height_conflict_cm,
            female_only_sites=frozenset(cfg.identity_female_only_sites),
            ts_genres=tuple(cfg.identity_ts_genres),
            virtual_genres=tuple(cfg.identity_virtual_genres),
            virtual_makers=tuple(cfg.identity_virtual_makers),
            virtual_title_keywords=tuple(cfg.identity_virtual_title_keywords),
            virtual_keyword_min_films=cfg.identity_virtual_keyword_min_films,
            anonymous_patterns=tuple(cfg.identity_anonymous_patterns),
            official_extra_min_groups=cfg.identity_official_extra_min_groups,
            name_link_min=cfg.identity_name_link_min,
        )


# ---------------------------------------------------------------- 性别


FEMALE_CAST_EVIDENCE = "female_only_cast"
"""(fork) ``infer_gender`` 的依据名: 只收女演员的站的影片出演栏列了她 (影片侧依据, 不算演员资料站证实)."""


class GenderVerdict(StrEnum):
    FEMALE = "female"
    UNDECIDED = "undecided"


@dataclass(frozen=True)
class GenderSignals:
    dmm_actress_ids: tuple[str, ...] = ()
    official_cast_films: int = 0
    """官方来源 (DMM / 片商官网等) 的出演者栏列了她的影片数."""
    female_only_site: str | None = None
    """作品核对通过的女演员专门站."""
    female_cast_site: str | None = None
    """(fork) 影片的来源快照里, 只收女演员的站 (设置 ``identity_female_only_sites``) 的出演栏列了她: 那个来源的站键."""
    javlibrary_films: int = 0
    """JavLibrary 演员栏列了她的影片数."""
    flag_level: str | None = None
    """变性 / 伪娘标记等级 (confirmed / suspected / name_only), 没有标记为空."""
    ts_genre_films: int = 0
    """带官方 TS / 伪娘类型标签的影片数 (她出演的)."""
    films: int = 0
    """读到的她出演的影片数 (最近若干部)."""
    virtual_films: int = 0
    """其中是 AI 作品 (官方类型标签 / 片商 / 标题关键词, 见 ``is_virtual_work``) 的影片数."""
    virtual_strong_films: int = 0
    """``virtual_films`` 里由官方类型标签或片商命中的 (不只是标题关键词) 影片数."""


def infer_gender(signals: GenderSignals) -> tuple[GenderVerdict, str, str]:
    """``(结论, 依据, 说明)``. 依据: ``dmm_actress_id`` / ``official_cast`` / ``female_only_site:<站>`` / ``female_only_cast`` / ``javlibrary_cast`` / ``""``."""
    ts_signal = signals.flag_level in ("confirmed", "suspected") or signals.ts_genre_films > 0
    if signals.dmm_actress_ids:
        return GenderVerdict.FEMALE, "dmm_actress_id", f"DMM 女优编号 {signals.dmm_actress_ids[0]}"
    if signals.official_cast_films > 0:
        return GenderVerdict.FEMALE, "official_cast", f"{signals.official_cast_films} 部影片的官方出演者栏列了她"
    if signals.female_only_site:
        return (
            GenderVerdict.FEMALE,
            f"female_only_site:{signals.female_only_site}",
            "只收女演员的资料站用作品对上了身份",
        )
    if signals.female_cast_site and not ts_signal:
        # (fork) 只收女演员的站在这部片的出演栏列了她: 栏里没有男优 (那类站不收), 但可能有 TS / 伪娘, 有那类信号时不判.
        return (
            GenderVerdict.FEMALE,
            FEMALE_CAST_EVIDENCE,
            f"只收女演员的站 {signals.female_cast_site} 在她的影片出演栏列了她",
        )
    if signals.javlibrary_films > 0:
        # (fork) JavLibrary 演员栏只作参考 (用户 12-18: 「可以做一个参考」「有可能有 TS」): 它不单独把人判成女性 (栏里可能列着 TS / 伪娘),
        # 性别要靠官方出演者栏 / DMM 女优编号 / 女演员专门站的作品核对; 有变性 / 伪娘信号时说明里点明.
        if ts_signal:
            return GenderVerdict.UNDECIDED, "", "JavLibrary 演员栏列了她, 但有变性 / 伪娘信号, 只作参考, 不判女性"
        return (
            GenderVerdict.UNDECIDED,
            "",
            f"{signals.javlibrary_films} 部影片的 JavLibrary 演员栏列了她, 只作参考, 不单凭它判女性",
        )
    return GenderVerdict.UNDECIDED, "", "没有性别证据"


# ---------------------------------------------------------------- 单一来源


class SourceVerdict(StrEnum):
    USE = "use"
    """(fork) 采用: 唯一的信息来源、不是占位 (有资料 / 头像 / 作品)、没有冲突 (用户 12-18 #9, 12-27); 与别的来源冲突由逐字段计票处理."""
    NO_USE = "no_use"
    REVIEW = "review"


_PROFILE_FIELDS = ("birthday", "birthplace", "height", "bust", "waist", "hip", "cup", "overview", "tagline")


def profile_field_count(meta: object) -> int:
    """页面给出的资料字段个数 (生日 / 出身 / 身高 / 三围 / 罩杯 / 简介 / 标语 / 头像 / 别名)."""
    count = sum(1 for name in _PROFILE_FIELDS if getattr(meta, name, None) not in (None, "", []))
    count += 1 if getattr(meta, "image_urls", None) else 0
    count += 1 if getattr(meta, "aliases", None) else 0
    return count


def has_real_profile(meta: object) -> bool:
    """页面有真正的资料项 (生日 / 出身 / 身高 / 三围 / 罩杯 / 简介 / 标语) 或头像; 只有名字和别名的不算 (用户 12-18 #9: 占位 = 只有名字、没资料没头像)."""
    return profile_field_count(meta) - (1 if getattr(meta, "aliases", None) else 0) > 0


def judge_unsettled_source(
    *,
    listed: int,
    common: int,
    window: int,
    sole_info_source: bool,
    placeholder_entry: bool,
    rules: IdentityRules,
    has_profile: bool = False,
    name_linked: bool = True,
    exclusive: bool = True,
    library_empty: bool = False,
    common_name: bool = False,
    other_pages: bool = False,
) -> tuple[SourceVerdict, str]:
    """没有被采用的来源的处置. ``listed`` 页面作品数, ``common`` 与库里影片重合数, ``window`` 页面日期窗口内库里影片数.

    单一来源「有作品能对上、没有别的来源冲突就采用」(不看资料项数) 在上游已经成立: 作品对上 (哪怕 1 部) 就是 ``Evidence.CONFIRMED``,
    来源被当作锚点采用, 依据 (作品重合几部) 写进身份记录, 冲突由逐字段计票转人工审; 所以走到这里的来源一定没有作品对得上.

    (fork) 单一来源的口径 (用户 12-18 #9, 12-27 选「不是占位、不冲突都可以用」, 不再要求有作品对得上、信息较全):
    占位 = 名字是占位名 / 匿名写法, 或页面没有资料项、没有头像 (别名不算) 也没有作品表. 它是这个人唯一的信息来源 (``sole_info_source``:
    没有锚定的别的来源; ``exclusive``: 也没有别的没锚定的页面; 几个没锚定的页面互相报同一个人不算佐证)、不是占位、展示名 / 可信别名在页面
    别名里有完整名字联系 (``name_linked``: 通用名, 即短假名 / 罗马字等, 对上的不算) -> 采用 (``USE``, 之后与别的来源冲突由逐字段计票处理); 唯一来源但不满足这些 -> 进审核.
    页面列了作品而库里有她的影片时, 另有已采用的页面 (``other_pages``, 哪怕它只有作品表) 就不算单一来源, 照多来源规则: 作品对不上不采用.
    不采用的: 只给标题的页面窗口内库里影片一部都对不上 (``window``, 进审核; 零重合不判不是同一人); 展示名是通用名 (``common_name``)、页面列了作品而库里
    她的影片一部都不在里面 (页面列着这个名字多半只是同名的另一个人, 进审核). 有别的来源在则不用."""
    if common >= 1:  # 防御: 上游已判 CONFIRMED, 正常走不到
        return SourceVerdict.REVIEW, f"作品对上 {common} 部但没有被采用, 请人核对"
    placeholder = placeholder_entry or (not has_profile and listed == 0)
    can_use = sole_info_source and exclusive and name_linked and not placeholder
    basis = "有资料或头像" if has_profile else "有作品表"
    if listed > 0:
        if window >= MIN_TITLE_ONLY_REVIEW_FILMS:
            return (
                SourceVerdict.REVIEW,
                f"页面列出 {listed} 部作品, 库里窗口内 {window} 部影片一部都对不上: 没有采用, 请人核对",
            )
        if other_pages and not library_empty:  # 多来源: 作品对不上的页面不采用
            can_use = False
        if can_use and common_name and not library_empty:
            return SourceVerdict.REVIEW, "展示名多人共用, 页面作品表里没有库里她的影片, 可能是同名的另一个人, 请人核对"
        if can_use:
            return (
                SourceVerdict.USE,
                f"单一来源采用: 它是这个人唯一的信息来源, {basis}, 不是占位, 没有别的来源冲突 (作品没对上只是没有佐证, 不算冲突)",
            )
        return SourceVerdict.REVIEW, "页面有作品表, 但没有作品对上, 请人核对"
    if sole_info_source and placeholder and exclusive:
        return SourceVerdict.NO_USE, "占位式条目 (只有名字, 没有资料、头像和作品), 不用也不进审核"
    if can_use:
        return SourceVerdict.USE, "单一来源采用: 它是这个人唯一的信息来源, 有资料或头像, 不是占位, 没有别的来源冲突"
    if sole_info_source:
        return SourceVerdict.REVIEW, "没有作品表可对照, 它是这个人唯一的信息来源, 请人核对"
    return SourceVerdict.NO_USE, "没有作品表可对照, 不用也不进审核"


# ---------------------------------------------------------------- 虚拟人物 / 匿名


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def is_virtual_work(
    *, genres: Iterable[str], maker: str | None, title: str | None, rules: IdentityRules
) -> tuple[bool, str]:
    """影片是不是 AI 作品 (虚拟人设): 官方类型标签 (整词相等) / 片商 / 标题关键词; 返回 ``(是否, 依据)``."""
    tag_set = {_fold(g) for g in genres if g}
    for tag in rules.virtual_genres:
        if _fold(tag) in tag_set:
            return True, f"类型标签「{tag}」"
    if maker and any(_fold(m) == _fold(maker) for m in rules.virtual_makers if m):
        return True, f"片商「{maker}」"
    text = _fold(title or "")
    for word in rules.virtual_title_keywords:
        if word and _fold(word) in text:
            return True, f"标题含「{word}」"
    return False, ""


def is_virtual_actor(film_flags: Collection[bool], *, min_films: int = 1) -> bool:
    """演员出演的影片全是 AI 作品 (至少 ``min_films`` 部) 才算虚拟人物; 混着真人作品的不判."""
    return len(film_flags) >= min_films and all(film_flags)


def is_virtual_actor_signals(signals: GenderSignals, *, min_films: int = 1, min_keyword_films: int = 2) -> bool:
    """影片全是 AI 作品的演员 (读到的影片都是 AI 作品) 才算虚拟人物.

    标题关键词是子串匹配, 只有 1 部片时不可靠 (「AI」字样的合集不等于 AI 作品): 要么有影片经官方类型标签 / 片商命中,
    要么至少 ``min_keyword_films`` 部影片都命中关键词."""
    if signals.films < min_films or signals.virtual_films < signals.films:
        return False
    return signals.virtual_strong_films >= 1 or signals.virtual_films >= max(min_keyword_films, 1)


AUTO_VIRTUAL_SOURCE = "auto_virtual"
"""``Actor.field_sources['gender']`` 的取值: 性别「虚拟」是按 AI 作品自动判的 (不是用户手工设的): 每次刮削复查, 不再成立就回退成未知."""


def decide_virtual_gender(
    *,
    gender: ActorGender,
    gender_source: str | None,
    gender_locked: bool,
    signals: GenderSignals,
    min_keyword_films: int = 2,
) -> ActorGender | None:
    """自动判虚拟的结论: 返回新的性别, ``None`` 表示不改.

    只从「未知」自动判成「虚拟」; 自动判过的 (``AUTO_VIRTUAL_SOURCE``) 每次复查, 不再全是 AI 作品就回退成「未知」;
    用户锁定 / 手工设的值、其它性别一律不动."""
    if gender_locked:
        return None
    virtual = is_virtual_actor_signals(signals, min_keyword_films=min_keyword_films)
    if gender is ActorGender.UNKNOWN and virtual:
        return ActorGender.VIRTUAL
    if gender is ActorGender.VIRTUAL and gender_source == AUTO_VIRTUAL_SOURCE and not virtual:
        return ActorGender.UNKNOWN
    return None


def is_anonymous_name(name: str, rules: IdentityRules | None = None) -> bool:
    """「N・Yさん」「Aさん」这类首字母加敬称的匿名写法."""
    text = unicodedata.normalize("NFKC", name).strip()
    patterns = (rules or IdentityRules()).anonymous_patterns
    return any(re.search(unicodedata.normalize("NFKC", p), text) for p in patterns)
