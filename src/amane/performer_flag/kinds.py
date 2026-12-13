"""标记用到的枚举与来源条目的数据形状 (无 I/O)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class FlagLevel(StrEnum):
    CONFIRMED = "confirmed"
    """有硬证据: 片带 DMM 类目, 或名单来源与我们这边的作品对得上."""
    SUSPECTED = "suspected"
    """片里有被判确认的演员, 但片本身没有硬证据 (只对影片)."""
    NAME_ONLY = "name_only"
    """名字与名单来源相同, 没有共同作品."""


class PerformerCategory(StrEnum):
    NEWHALF = "newhalf"
    """ニューハーフ (界面: 变性人)."""
    OTOKONOKO = "otokonoko"
    """男の娘 (界面: 伪娘)."""
    CROSSDRESSER = "crossdresser"
    """女装子 (界面: 女装男性)."""
    CROSSDRESS_ANY = "crossdress_any"
    """只知道是 男の娘 / 女装子 之一 (DMM 类目只到这一级; 界面: 伪娘或女装男性)."""
    UNKNOWN = "unknown"
    """来源没给出类别 (界面: 类别未知)."""


CROSSDRESS_FAMILY = frozenset(
    {PerformerCategory.OTOKONOKO, PerformerCategory.CROSSDRESSER, PerformerCategory.CROSSDRESS_ANY}
)


class ListSource(StrEnum):
    AV_SOMURIE = "av_somurie"
    NHPEDIA = "nhpedia"


@dataclass(frozen=True)
class CategoryBasis:
    """一条类别依据: 来源上的原文 (日文类目名、定义句、词频) 加映射后的枚举, 以后改映射时靠原文重算."""

    source: str
    text: str
    category: PerformerCategory


@dataclass
class SourceActor:
    """名单来源里的一个演员条目."""

    source: ListSource
    key: str
    name: str
    names: tuple[str, ...]
    """含 ``name`` 在内的全部写法 (别名、括号里的名字)."""
    url: str
    categories: tuple[PerformerCategory, ...] = ()
    """来源页自己给出的类别 (没有为空); av-somurie 的按文章统计在判定时另算."""
    bases: tuple[CategoryBasis, ...] = ()
    profile: dict[str, str] = field(default_factory=dict)
    """原文字段 (竿・玉 等), 只展示."""


@dataclass
class SourceWork:
    """名单来源里一条作品记录. ``number_key`` 为空表示这篇文章没取出番号 (仍记, 供类别统计)."""

    source: ListSource
    actor_key: str
    ref: str
    """来源内的作品出处标识 (文章 id / 页面作品序号)."""
    number_key: str
    label: str
    url: str
    cats: tuple[PerformerCategory, ...] = ()
    """作品所在的顶层分类映射 (av-somurie 文章属于「ニューハーフ」「女装・男の娘」时)."""
    words: tuple[PerformerCategory, ...] = ()
    """标题里出现的 男の娘 / 女装子 词."""
    cast_size: int | None = None
    """来源记这条作品有几位演员; 未知为 ``None``."""
