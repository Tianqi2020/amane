"""(fork) 实体发售日 / 配信日的取值: 从所有身份通过的快照里收集, 再版日不当实体日, 站间不一致时按独立站点票数取.

纯函数, 不读配置与数据库; 引擎 (``engine._resolve_release_dates``) 把各快照整理成 ``DateSource`` 再交给这里.

规则 (用户 12-16 定):

- 旧 NFO 不是依据, 这里只看网上各站的日期.
- 声明了 ``release_physical`` 的站才给实体日; 只给 ``release`` 的站 (javbus 实测是配信口径) 不当实体日, 只作对照.
- 再版日不当实体日: 快照的版次判为包装版 / 再版时, 它的「实体日」记为再版日; DMM 通販商品的图片 cid 带 ``so`` / ``dod`` 等后缀时只是线索,
  还要它的日期比别的独立站的日期晚 ``REISSUE_GAP_DAYS`` 天以上才当再版日 (``nsps675so`` 与各站同日, 不是再版);
  某站的实体日比它自己的配信日晚 ``REISSUE_GAP_DAYS`` 天以上、而另一份快照 (含同一站点组的镜像) 给出接近该配信日的实体日时, 也丢掉当再版日.
- 各站实体日不一致时, 取有 ``MIN_INDEPENDENT_SITES`` 个以上独立站点组支持的最早日期; 没有这样的日期时不单凭取值顺序 (Q409, 清单 A-08 /
  E-10): DMM 页面写了实体日取它的; 没有就取写同一天的独立站点组最多的那个 (配信日、没声明种类的日期写同一天的也算), 打平才按取值顺序.
  片商官网 / mgstage 排最前且别的来源组写着同一天的照旧取它.
- 选定的值只有一个独立来源、而别的来源同一口径 (实体对实体、配信对配信) 的日期超出 ``DATE_AGREE_DAYS`` 天容差, 或任一口径的日期相差
  ``REVIEW_GAP_DAYS`` 天以上时, 记成待人工审 (值仍照取: 清单 A-08 首选 DMM, 可能写错不自动换). 没有别的说法的单一来源日期照取.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from ..crawlers.editions import EditionKind, image_cid, is_reissue_cid, late_enough_for_reissue, source_edition
from ..crawlers.models import MediaMetadata
from ..crawlers.site_roles import STUDIO_OFFICIAL_SITES
from .actor_merge import NON_INDEPENDENT_SITES, site_group
from .identity import DATE_AGREE_DAYS, parse_date

REISSUE_GAP_DAYS = 365
"""实体日比同一站自己的配信日晚这么多天以上, 又有别的站给出接近配信日的实体日: 当再版日."""
REVIEW_GAP_DAYS = 365
"""选定的单一来源日期与别的来源另一口径的日期 (实体 / 配信) 相差这么多天以上: 转人工审; 同一口径的超出 ``DATE_AGREE_DAYS`` 就转."""
MIN_INDEPENDENT_SITES = 2

_REISSUE_EDITIONS = frozenset({EditionKind.REISSUE, EditionKind.PACKAGING, EditionKind.BLURAY, EditionKind.RENTAL})


@dataclass(frozen=True)
class DateSource:
    """一个快照给出的日期 (已去掉再版日)."""

    key: str
    physical: str | None = None
    digital: str | None = None
    undeclared: str | None = None
    """没声明种类的 ``release`` (只在 ``physical`` / ``digital`` 都没有时才有): 只作对照."""
    reissue: str | None = None
    suffix_clue: bool = False
    """DMM 商品图的 cid 带再版后缀 (``so`` 等): 只是线索, ``physical`` 是否真是再版日要看别的站的日期 (``_drop_reissue_like``)."""

    @property
    def group(self) -> str:
        return site_group(self.key)


@dataclass(frozen=True)
class ReleaseReview:
    """选定的日期只有一个独立来源、别的来源与它分歧."""

    chosen: str
    chosen_key: str
    others: dict[str, str]
    """别的来源 (按快照键) 的日期."""
    store_preferred: bool = False
    """``chosen`` 是按 MGSTAGE 版本改用的 DMM / MGSTAGE 日期 (不一定只有一个独立来源)."""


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


_CID_SITES = frozenset({"dmm", "r18dev"})
"""商品图地址里带 DMM cid 的站 (r18dev 是 DMM 商品的镜像)."""


def has_reissue_suffix(key: str, data: MediaMetadata) -> bool:
    """DMM 商品图的 cid 带再版后缀 (``REISSUE_SUFFIXES``): 只是线索, 不单独判再版 (要日期证据, 见 ``_drop_reissue_like``).
    r18dev 镜像的是 DMM 的商品号 (图片地址里同样是 DMM 的 cid), 按同一口径识别."""
    if key.split(":", 1)[0] not in _CID_SITES:
        return False
    urls = [*data.thumb_urls, *data.poster_urls]
    return any((cid := image_cid(url)) is not None and is_reissue_cid(cid) for url in urls)


def is_reissue_snapshot(key: str, data: MediaMetadata) -> bool:
    """这个快照的实体日是再版日: 快照版次是包装 / 再版, 或另存了 ``release_reissue`` (带再版后缀 cid 的 DMM 快照除外: 旧代码单凭后缀把日期
    挪进了 ``release_reissue``, 现在要日期证据才算, 见 ``source_of``)."""
    if has_reissue_suffix(key, data):
        own = source_edition(data.edition)
        return own is not None and own.kind in _REISSUE_EDITIONS
    if data.release_reissue:
        return True
    own = source_edition(data.edition)  # 引擎推断后写进旧快照的版次不算来源事实
    return own is not None and own.kind in _REISSUE_EDITIONS


def source_of(key: str, data: MediaMetadata) -> DateSource | None:
    """把快照整理成 ``DateSource``; 没有任何日期返回 ``None``. 旧 NFO (``local_nfo``) 不是来源: 不取值、不当对照, 一律 ``None``."""
    if key.split(":", 1)[0] in NON_INDEPENDENT_SITES:
        return None
    physical, digital = data.release_physical, data.release_digital
    reissue = data.release_reissue
    clue = False
    if (physical or reissue) and has_reissue_suffix(key, data) and not is_reissue_snapshot(key, data):
        # 再版后缀只是线索: 日期先当实体日, 由 ``pick_dates`` 按别的站的日期决定要不要丢 (旧快照把它挪进了 release_reissue, 也捡回来).
        physical, reissue, clue = physical or reissue, None, True
    elif physical and is_reissue_snapshot(key, data):
        reissue, physical = reissue or physical, None
    undeclared = data.release if not (physical or digital or reissue) else None
    if not (physical or digital or reissue or undeclared):
        return None
    return DateSource(key, physical, digital, undeclared, reissue, clue)


def _days(a: str | None, b: str | None) -> int | None:
    x, y = parse_date(a), parse_date(b)
    return None if x is None or y is None else (x - y).days


def _near(a: str, b: str) -> bool:
    gap = _days(a, b)
    return gap is not None and abs(gap) <= DATE_AGREE_DAYS


def _drop_reissue_like(sources: Sequence[DateSource]) -> tuple[list[DateSource], list[tuple[str, str]]]:
    """丢掉再版日: (1) 带再版后缀线索的站, 实体日比别的站的日期 (实体 / 配信 / 没声明种类, 含 DMM 镜像) 晚一年以上; (2) 实体日比它自己的配信日晚
    一年以上、而另一份快照有接近该配信日的实体日 (只给配信口径日期的站不算: 先配信几年后出盘的片照取实体日)."""
    kept: list[DateSource] = []
    dropped: list[tuple[str, str]] = []
    for source in sources:
        if source.suffix_clue and source.physical:
            others = [
                parse_date(day)
                for other in sources
                if other.key != source.key  # 同组的镜像 (r18dev 是 DMM 原版商品的镜像) 也是「原版」的证据, 只排除自己
                for day in (other.physical, other.digital, other.undeclared)
                if day
            ]
            others.append(parse_date(source.digital))  # 同一站自己的配信日 (原版的上架日) 也算证据
            if late_enough_for_reissue(parse_date(source.physical), others):
                dropped.append((source.key, source.physical))
                kept.append(DateSource(source.key, None, source.digital, None, source.physical))
                continue
        if source.physical and source.digital:
            gap = _days(source.physical, source.digital)
            if gap is not None and gap > REISSUE_GAP_DAYS:
                supported = any(
                    # (fork) 同组的另一份快照 (同一商品的镜像) 留着原来的实体日也算: DMM 重出盘时把页面上的实体日换成新的.
                    other.key != source.key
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


_MAKER_PAGES = STUDIO_OFFICIAL_SITES | {"mgstage"}
_DMM_PAGES = frozenset({"dmm", "wayback_dmm"})


def _without_majority(sources: Sequence[DateSource], entries: Sequence[tuple[str, str, str]]) -> tuple[str, str]:
    """(fork, Q409) 没有两个独立站点组支持的簇可取时, 在 ``entries`` (日期, 来源键, 站点组) 里挑 (见模块说明)."""
    value, key, group = entries[0]
    if key.split(":", 1)[0] in _MAKER_PAGES and any(s.physical == value and s.group != group for s in sources):
        return value, key
    for day, source, _ in entries:
        if source.split(":", 1)[0] in _DMM_PAGES:
            return (value, key) if day == value else (day, source)

    def votes(entry: tuple[str, str, str]) -> int:
        return len({s.group for s in sources if entry[0] in (s.physical, s.digital, s.undeclared)})

    best = max(entries, key=votes)  # ``max`` 取第一个最大: 打平按取值顺序
    return best[0], best[1]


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
    return _without_majority(sources, entries if len(clusters) > 1 else clusters[0])


def _prefer(sources: Sequence[DateSource], chosen: tuple[str, str]) -> tuple[str, str]:
    """票数之后的两条优先次序, 只在相近的日期 (同一次发售的不同写法) 之间换.

    选中的是片商官网 / mgstage: 别的来源组没有写同一天、却有两个以上独立组写同一个别的日期时取多数; 否则保持.
    选中的是别的站: DMM 页面 (含存档页) 写了实体日就用它的.
    """
    value, key = chosen
    site = key.split(":", 1)[0]
    if site in _MAKER_PAGES:
        others = [s for s in sources if s.physical and s.group != site_group(key)]
        if any(s.physical == value for s in others):
            return chosen
        votes: dict[str, set[str]] = {}
        for source in others:
            if source.physical and _near(source.physical, value):
                votes.setdefault(source.physical, set()).add(source.group)
        for day, groups in sorted(votes.items(), key=lambda item: -len(item[1])):
            if len(groups) >= MIN_INDEPENDENT_SITES:
                return day, next(s.key for s in others if s.physical == day)
        return chosen
    for source in sources:
        if source.key.split(":", 1)[0] in _DMM_PAGES and source.physical and _near(source.physical, value):
            return chosen if source.physical == value else (source.physical, source.key)
    return chosen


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
    if picked.physical is not None:
        picked.physical = _prefer(usable, picked.physical)
    chosen = picked.physical or picked.digital
    if chosen is not None:
        picked.review = _single_source_review(usable, chosen)
    return picked


def disagrees(sources: Sequence[DateSource], chosen: tuple[str, str], key: str, day: str) -> bool:
    """来源 ``key`` 的日期 ``day`` 与选定的 ``chosen`` 算不算分歧: 同一口径超出 ``DATE_AGREE_DAYS`` 天, 或任一口径相差 ``REVIEW_GAP_DAYS`` 天以上."""
    value, chosen_key = chosen
    gap = _days(day, value)
    if gap is None or _near(day, value):
        return False
    # 同一口径的日期: 选的是实体日就比实体日 (配信先行、碟晚出是常事), 否则比配信日与没声明种类的日期
    entity = any(source.key == chosen_key and source.physical == value for source in sources)
    comparable = [
        date_
        for source in sources
        if source.key == key
        for date_ in ((source.physical,) if entity else (source.digital, source.undeclared))
    ]
    return day in comparable or abs(gap) >= REVIEW_GAP_DAYS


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
            if disagrees(sources, chosen, source.key, day):
                others.setdefault(source.key, day)
    supporters.add(group)
    if len(supporters) >= MIN_INDEPENDENT_SITES or not others:
        return None
    return ReleaseReview(value, key, others)
