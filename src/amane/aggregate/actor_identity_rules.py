"""演员身份核对的补充规则 (纯函数, 无 I/O): 性别推断、单一来源的处置、虚拟人物与匿名占位名的识别.

阈值与站点清单都集中在 ``IdentityRules`` (默认值与 ``ActorScrapingConfig`` 里 ``identity_*`` 设置一致, 由调用方从配置构造).

1. **性别推断** (``infer_gender``): 性别未知时, 不能因为「站点没被采用 -> 没有性别 -> 站点不被采用」一直卡住. 下列任一成立就判为女性并记依据:
   DMM 女优编号对得上 (``dmm_actress_id``); 官方影片页的出演者栏列了她 (``official_cast``); 只收女演员的资料站用作品对上身份 (``female_only_site``).
   只是同名、没有作品证据的不算. JavLibrary 的演员栏只列女演员 (库里 1661 份快照 2894 个署名全是女性), 但 TS / 伪娘也会列进去, 所以它只算
   「不是男演员」的证据 (``javlibrary_cast``): 演员有变性 / 伪娘标记 (confirmed / suspected) 或影片带官方类型标签 (``ts_genres``) 时, 不凭它判女性.
2. **单一来源的处置** (``judge_unsettled_source``): 作用于没有作品证据、本来要进审核的来源.
   页面有作品表而库里窗口内的影片一部都对不上 -> 不是同一人 (不进审核); 没有作品表可对照 -> 不用也不进审核, 只有它是这个人唯一的信息来源、
   且不是占位式条目时才进审核; 有作品证据且资料较全且不与别的来源冲突 -> 采用, 依据记进身份记录.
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

if TYPE_CHECKING:
    from ..config.manager import ActorScrapingConfig

__all__ = [
    "DEFAULT_FEMALE_ONLY_SITES",
    "GenderSignals",
    "GenderVerdict",
    "IdentityRules",
    "SourceVerdict",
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


@dataclass(frozen=True)
class IdentityRules:
    """身份核对的可配置规则 (设置 ``actor_scraping.identity_*``)."""

    min_foreign_films: int = 1
    """页面有作品表、库里窗口内至少这么多部影片却一部都对不上, 就判不是同一人 (原为 3)."""
    single_source_min_fields: int = 4
    """单一来源采用时资料至少有几个字段 (生日 / 身高 / 三围 / 罩杯 / 出身 / 简介 / 头像等)."""
    female_only_sites: frozenset[str] = frozenset(DEFAULT_FEMALE_ONLY_SITES)
    ts_genres: tuple[str, ...] = DEFAULT_TS_GENRES
    """官方类型标签: 影片带这些标签时, 只凭 JavLibrary 演员栏不判女性."""
    virtual_genres: tuple[str, ...] = DEFAULT_VIRTUAL_GENRES
    virtual_makers: tuple[str, ...] = ()
    virtual_title_keywords: tuple[str, ...] = ("AI生成", "AIが", "AI美女", "AIグラビア", "生成AI")
    anonymous_patterns: tuple[str, ...] = DEFAULT_ANONYMOUS_PATTERNS
    official_extra_min_groups: int = 3
    """库里有、官方名单没有的演员, 至少被这么多个非官方独立来源组列出才保留."""

    @classmethod
    def from_config(cls, cfg: ActorScrapingConfig) -> IdentityRules:
        return cls(
            min_foreign_films=cfg.identity_min_foreign_films,
            single_source_min_fields=cfg.identity_single_source_min_fields,
            female_only_sites=frozenset(cfg.identity_female_only_sites),
            ts_genres=tuple(cfg.identity_ts_genres),
            virtual_genres=tuple(cfg.identity_virtual_genres),
            virtual_makers=tuple(cfg.identity_virtual_makers),
            virtual_title_keywords=tuple(cfg.identity_virtual_title_keywords),
            anonymous_patterns=tuple(cfg.identity_anonymous_patterns),
            official_extra_min_groups=cfg.identity_official_extra_min_groups,
        )


# ---------------------------------------------------------------- 性别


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


def infer_gender(signals: GenderSignals) -> tuple[GenderVerdict, str, str]:
    """``(结论, 依据, 说明)``. 依据: ``dmm_actress_id`` / ``official_cast`` / ``female_only_site:<站>`` / ``javlibrary_cast`` / ``""``."""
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
    if signals.javlibrary_films > 0:
        if ts_signal:
            return GenderVerdict.UNDECIDED, "", "JavLibrary 演员栏列了她, 但有变性 / 伪娘信号, 只算不是男演员, 不判女性"
        return (
            GenderVerdict.FEMALE,
            "javlibrary_cast",
            f"{signals.javlibrary_films} 部影片的 JavLibrary 演员栏列了她 (该栏只列女演员)",
        )
    return GenderVerdict.UNDECIDED, "", "没有性别证据"


# ---------------------------------------------------------------- 单一来源


class SourceVerdict(StrEnum):
    ADOPT = "adopt"
    NOT_SAME = "not_same"
    NO_USE = "no_use"
    REVIEW = "review"


_PROFILE_FIELDS = ("birthday", "birthplace", "height", "bust", "waist", "hip", "cup", "overview", "tagline")


def profile_field_count(meta: object) -> int:
    """页面给出的资料字段个数 (生日 / 出身 / 身高 / 三围 / 罩杯 / 简介 / 标语 / 头像 / 别名)."""
    count = sum(1 for name in _PROFILE_FIELDS if getattr(meta, name, None) not in (None, "", []))
    count += 1 if getattr(meta, "image_urls", None) else 0
    count += 1 if getattr(meta, "aliases", None) else 0
    return count


def judge_unsettled_source(
    *,
    listed: int,
    common: int,
    window: int,
    cast_confirmed: bool,
    fields: int,
    conflicts_with_others: bool,
    sole_info_source: bool,
    placeholder_entry: bool,
    rules: IdentityRules,
) -> tuple[SourceVerdict, str]:
    """没有被采用的来源的处置. ``listed`` 页面作品数, ``common`` 与库里影片重合数, ``window`` 页面日期窗口内库里影片数."""
    if common >= 1 or cast_confirmed:
        if conflicts_with_others:
            return SourceVerdict.REVIEW, "有作品证据, 但与别的来源冲突"
        if fields < rules.single_source_min_fields:
            return (
                SourceVerdict.REVIEW,
                f"有作品证据, 但资料只有 {fields} 项 (不足 {rules.single_source_min_fields} 项)",
            )
        return SourceVerdict.ADOPT, f"单一来源采用: 作品对上 {common} 部, 资料 {fields} 项, 与别的来源不冲突"
    if listed > 0:
        if window >= rules.min_foreign_films:
            return (
                SourceVerdict.NOT_SAME,
                f"页面列出 {listed} 部作品, 库里窗口内 {window} 部影片一部都对不上: 不是同一人",
            )
        return SourceVerdict.REVIEW, "页面有作品表, 但库里窗口内的影片不足以比出结果, 请人核对"
    if sole_info_source and not placeholder_entry:
        return SourceVerdict.REVIEW, "没有作品表可对照, 但它是这个人唯一的信息来源"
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


def is_virtual_actor_signals(signals: GenderSignals, *, min_films: int = 1) -> bool:
    """影片全是 AI 作品的演员 (读到的影片都是 AI 作品) 才算虚拟人物."""
    return signals.films >= min_films and signals.virtual_films >= signals.films


def is_anonymous_name(name: str, rules: IdentityRules | None = None) -> bool:
    """「N・Yさん」「Aさん」这类首字母加敬称的匿名写法."""
    text = unicodedata.normalize("NFKC", name).strip()
    patterns = (rules or IdentityRules()).anonymous_patterns
    return any(re.search(unicodedata.normalize("NFKC", p), text) for p in patterns)
