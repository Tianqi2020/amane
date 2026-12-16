"""(fork) 实体发售日 / 配信日的取值: 从所有身份通过的快照里收集, 再版日不当实体日, 站间不一致时按独立站点票数取.

纯函数, 不读配置与数据库; 引擎 (``engine._resolve_release_dates``) 把各快照整理成 ``DateSource`` 再交给这里.

规则 (用户 12-16 定):

- 旧 NFO 不是依据, 这里只看网上各站的日期.
- 声明了 ``release_physical`` 的站才给实体日; 只给 ``release`` 的站 (javbus 实测是配信口径) 不当实体日, 只作对照.
- 再版日不当实体日: DMM 通販商品的图片 cid 带 ``so`` / ``dod`` 等后缀, 或快照的版次判为包装版 / 再版时, 它的「实体日」记为再版日;
  某站的实体日比它自己的配信日晚 ``REISSUE_GAP_DAYS`` 天以上、而别的独立站给出接近该配信日的实体日时, 也丢掉当再版日.
- 各站实体日不一致时, 取有 ``MIN_INDEPENDENT_SITES`` 个以上独立站点组支持的最早日期; 没有这样的日期时按取值顺序取第一个.
- 选定的值只有一个独立来源、而且与别的来源的日期相差 ``REVIEW_GAP_DAYS`` 天以上时, 记成待人工审 (值仍照取).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from ..crawlers.editions import EditionKind, image_cid, is_reissue_cid, source_edition
from ..crawlers.models import MediaMetadata
from .actor_merge import site_group
from .identity import DATE_AGREE_DAYS, parse_date

REISSUE_GAP_DAYS = 365
"""实体日比同一站自己的配信日晚这么多天以上, 又有别的站给出接近配信日的实体日: 当再版日."""
REVIEW_GAP_DAYS = 365
"""选定的单一来源日期与别的来源相差这么多天以上: 转人工审."""
MIN_INDEPENDENT_SITES = 2

_REISSUE_EDITIONS = frozenset({EditionKind.REISSUE, EditionKind.PACKAGING})


@dataclass(frozen=True)
class DateSource:
    """一个快照给出的日期 (已去掉再版日)."""

    key: str
    physical: str | None = None
    digital: str | None = None
    undeclared: str | None = None
    """没声明种类的 ``release`` (只在 ``physical`` / ``digital`` 都没有时才有): 只作对照."""
    reissue: str | None = None

    @property
    def group(self) -> str:
        return site_group(self.key)


@dataclass(frozen=True)
class ReleaseReview:
    """选定的日期只有一个独立来源、却与别的来源相差一年以上."""

    chosen: str
    chosen_key: str
    others: dict[str, str]
    """别的来源 (按快照键) 的日期."""


@dataclass
class PickedDates:
    physical: tuple[str, str] | None = None
    """(日期, 来源键)"""
    digital: tuple[str, str] | None = None
    reissue: tuple[str, str] | None = None
    """只有再版日、没有别的日期时的最后兜底 (不当实体日)."""
    dropped: list[tuple[str, str]] = field(default_factory=list)
    """被判为再版日而丢掉的实体日 (来源键, 日期)."""
    review: ReleaseReview | None = None


def is_reissue_snapshot(key: str, data: MediaMetadata) -> bool:
    """这个快照的实体日是再版日: 已另存 ``release_reissue``、快照版次是包装 / 再版, 或 DMM 商品图的 cid 带再版后缀 (旧快照没有前者)."""
    if data.release_reissue:
        return True
    own = source_edition(data.edition)  # 引擎推断后写进旧快照的版次不算来源事实
    if own is not None and own.kind in _REISSUE_EDITIONS:
        return True
    if key.split(":", 1)[0] != "dmm":
        return False
    urls = [*data.thumb_urls, *data.poster_urls]
    return any((cid := image_cid(url)) is not None and is_reissue_cid(cid) for url in urls)


def source_of(key: str, data: MediaMetadata) -> DateSource | None:
    """把快照整理成 ``DateSource``; 没有任何日期返回 ``None``."""
    physical, digital = data.release_physical, data.release_digital
    reissue = data.release_reissue
    if physical and is_reissue_snapshot(key, data):
        reissue, physical = reissue or physical, None
    undeclared = data.release if not (physical or digital or reissue) else None
    if not (physical or digital or reissue or undeclared):
        return None
    return DateSource(key, physical, digital, undeclared, reissue)


def _days(a: str | None, b: str | None) -> int | None:
    x, y = parse_date(a), parse_date(b)
    return None if x is None or y is None else (x - y).days


def _near(a: str, b: str) -> bool:
    gap = _days(a, b)
    return gap is not None and abs(gap) <= DATE_AGREE_DAYS


def _drop_reissue_like(sources: Sequence[DateSource]) -> tuple[list[DateSource], list[tuple[str, str]]]:
    """实体日比它自己的配信日晚一年以上、而别的独立站有接近该配信日的实体日: 丢掉 (再版日)."""
    kept: list[DateSource] = []
    dropped: list[tuple[str, str]] = []
    for source in sources:
        if source.physical and source.digital:
            gap = _days(source.physical, source.digital)
            if gap is not None and gap > REISSUE_GAP_DAYS:
                supported = any(
                    other.group != source.group
                    and other.physical
                    and (diff := _days(other.physical, source.digital)) is not None
                    and abs(diff) <= REISSUE_GAP_DAYS
                    for other in sources
                )
                if supported:
                    dropped.append((source.key, source.physical))
                    kept.append(DateSource(source.key, None, source.digital, None, source.physical))
                    continue
        kept.append(source)
    return kept, dropped


def _pick_physical(sources: Sequence[DateSource]) -> tuple[str, str] | None:
    entries = [(s.physical, s.key, s.group) for s in sources if s.physical]
    if not entries:
        return None
    clusters: list[list[tuple[str, str, str]]] = []
    for entry in entries:
        for cluster in clusters:
            if _near(cluster[0][0], entry[0]):
                cluster.append(entry)
                break
        else:
            clusters.append([entry])
    supported = [c for c in clusters if len({group for _, _, group in c}) >= MIN_INDEPENDENT_SITES]
    if len(clusters) > 1 and supported:
        best = min(supported, key=lambda c: min(parse_date(d) or date.max for d, _, _ in c))
        # 簇里按取值顺序第一个给出最早日期的站.
        earliest = min(best, key=lambda e: (parse_date(e[0]) or date.max, entries.index(e)))
        return earliest[0], earliest[1]
    first = entries[0]
    return first[0], first[1]


def pick_dates(sources: Sequence[DateSource]) -> PickedDates:
    """``sources`` 按取值顺序 (降级站在最后); 返回选定的实体日 / 配信日 (各自带来源键)、再版日与待审记录."""
    usable, dropped = _drop_reissue_like(sources)
    picked = PickedDates(dropped=dropped)
    picked.physical = _pick_physical(usable)
    for source in usable:
        if picked.digital is None and source.digital:
            picked.digital = (source.digital, source.key)
        if picked.reissue is None and source.reissue:
            picked.reissue = (source.reissue, source.key)
    chosen = picked.physical or picked.digital
    if chosen is not None:
        picked.review = _single_source_review(usable, chosen)
    return picked


def _single_source_review(sources: Sequence[DateSource], chosen: tuple[str, str]) -> ReleaseReview | None:
    value, key = chosen
    group = site_group(key)
    supporters = set()
    others: dict[str, str] = {}
    for source in sources:
        for day in (source.physical, source.digital, source.undeclared):
            if not day:
                continue
            if _near(day, value):
                supporters.add(source.group)
                continue
            gap = _days(day, value)
            if gap is not None and abs(gap) >= REVIEW_GAP_DAYS:
                others.setdefault(source.key, day)
    supporters.add(group)
    if len(supporters) >= MIN_INDEPENDENT_SITES or not others:
        return None
    return ReleaseReview(value, key, others)
