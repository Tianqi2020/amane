"""合集识别用到的枚举."""

from enum import StrEnum


class CompilationKind(StrEnum):
    CLIPS = "clips"
    """短片合并: 几条单独卖的短片合并成一张 DVD."""
    SELECTION = "selection"
    """精选总集编: 从几部原片里剪出来的."""
    RECUT = "recut"
    """重新剪辑: 一部原片剪短或改编后换番号再卖."""


class LinkBasis(StrEnum):
    """一条收录关系的依据. 同一条关系可以有几个."""

    USER = "user"
    SOUND = "sound"
    AVBASE = "avbase"
    PLOT = "plot"
    INFERRED = "inferred"


class LinkLevel(StrEnum):
    """可靠程度, 由依据决定 (``level_of``)."""

    CONFIRMED = "confirmed"
    """已证实: 声纹对上或用户确认."""
    STATED = "stated"
    """网站写明: avbase 名单或商品简介给出."""
    INFERRED = "inferred"
    """推断: 同系列、更早发售、演员逐一对得上."""
    CANDIDATE = "candidate"
    """可能: 只有一部分条件吻合, 折叠显示, 不计入部数."""


class SoundScope(StrEnum):
    """给片库里现有的影片取声纹的范围."""

    OFF = "off"
    RELATED = "related"
    """总集编与可能收录在里面的片."""
    ALL = "all"


class SoundPhase(StrEnum):
    OFF = "off"
    IDLE = "idle"
    TAKING = "taking"
    """在读视频的声音."""
    COMPARING = "comparing"
    OFF_HOURS = "off_hours"
    """还有片库里的影片要取, 不在设定的时段里."""
    LOW_MEMORY = "low_memory"
    NO_FFMPEG = "no_ffmpeg"
    STALLED = "stalled"
    """影片所在的盘没有响应, 过一会再读."""
    FAILED = "failed"
    """(fork, Q422) 上一步出错了, 过一会再试; 连着出错另进告警栏."""


class SourcePresence(StrEnum):
    """组成合集的片在不在库里."""

    ALL = "all"
    SOME = "some"
    NONE = "none"


class OverlapPresence(StrEnum):
    """(fork) 一部片的内容是不是已经在别的片里."""

    CANDIDATE = "candidate"
    """内容已在库 · 可弃置候选."""
    SAME = "same"
    """内容相同, 两部都标, 不预选."""
    POSSIBLE = "possible"
    """可能已在库."""


class OverlapRelation(StrEnum):
    """(fork) 从被标的一部看."""

    RECUT_OF = "recut_of"
    """被标的是重新剪辑, 内容在原片里."""
    EXCERPT_OF = "excerpt_of"
    """被标的是别的合集一方, 内容在原片里."""
    INCLUDED_IN = "included_in"
    """被标的是原片, 内容被合集收录."""
    REISSUE_OF = "reissue_of"
    """重发对."""


class OverlapBasis(StrEnum):
    SOUND = "sound"
    USER = "user"
    STATED = "stated"
    CATALOG = "catalog"


class FilmForm(StrEnum):
    """(fork) 影片的形态, 只在软件里用."""

    DIGITAL_SHORT = "digital_short"
    """配信短片."""


PRESENCE_ORDER: tuple[OverlapPresence, ...] = (
    OverlapPresence.CANDIDATE,
    OverlapPresence.SAME,
    OverlapPresence.POSSIBLE,
)


COMPILATION_TAGS: dict[CompilationKind, str] = {
    CompilationKind.CLIPS: "短片合并",
    CompilationKind.SELECTION: "合集",
    CompilationKind.RECUT: "重新剪辑",
}
"""各种合集写进影片的标签; 都在 ``data/genre_seed.json`` 登记为固定类别, 类别收敛原样保留."""

TAG_LEVELS = frozenset({LinkLevel.CONFIRMED, LinkLevel.STATED})
"""推断出来的只在界面显示, 不写标签 (标签会进 NFO), 也不改变影片放在哪."""
STATED_BASES = frozenset({LinkBasis.AVBASE, LinkBasis.PLOT})


def level_of(bases: frozenset[LinkBasis]) -> LinkLevel:
    if bases & {LinkBasis.USER, LinkBasis.SOUND}:
        return LinkLevel.CONFIRMED
    if bases & STATED_BASES:
        return LinkLevel.STATED
    return LinkLevel.INFERRED
