"""(fork) 片商官网的系列叫法与 DMM 的叫法对照 (纯函数): 只有官网叫法、没有 DMM 系列 ID 的本地系列是 DMM 的哪个系列.

DMM 有时没把一部片挂进系列, 系列名只好取片商官网的; 官网与 DMM 对同一个系列又可能各叫各的 (简称、和谐后的用词、完全另取的名字),
光比名字认不出来, 这部片就单独成了一个「未找到系列 ID」的系列. 依据改用影片: 库里别的片同时有官网叫法和 DMM 系列 ID 的,
就是两边叫法的对照. 判定只看有几部片这么对应, 不写死任何名字:

- 名字相关 (``names_related``) 的要 2 部以上, 名字毫不相干的要 3 部以上且占这个官网叫法的 8 成, 并且都要是第二名的 2 倍以上: 可以自动合并;
- 不够的 (常见是只有 1 部) 进待审, 把对照的番号写进理由, 由人定.

DMM 自己也用这个名字当系列名的不算 (那是 DMM 的另一个系列, 不是官网的另一种叫法). 合并方向固定为 DMM 那边的本地系列: 同一官网叫法的其余影片本来就归在它名下.

影片自己没挂系列、但 DMM 有同一家片商的同名系列的, 由 ``named_like`` 按名字认 (不限片商会认错: 镜像里同名的系列八成是不同片商的).

找不到对应的系列由 ``unresolved_reason`` 写明原因: 系列名是哪些站、哪几部片给的, DMM 有没有这几部片.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES
from ..aggregate.stale import current_sources
from ..aggregate.unmask import MASK_CHARS, wildcard_equal
from ..crawlers.series_link import names_related
from ..enums import SiteName
from ..utils.name_key import match_key
from .series_link_check import same_series_name

if TYPE_CHECKING:
    from ..crawlers.models import SeriesRef
    from ..db.models import Metadata
    from ..db.repos import FilmSeriesNames

__all__ = ["OfficialNameMatch", "named_like", "official_name_matches", "unresolved_reason"]

MIN_FILMS: Final = 2
MIN_FILMS_UNRELATED: Final = 3
SHARE_UNRELATED: Final = 0.8
LEAD_FACTOR: Final = 2
_SHOWN: Final = 5
_PLACEHOLDERS: Final = frozenset("○〇◯")
"""泛指占位: 能换成很多个具体名字, 只看名字认不出是不是同一个系列."""
_DMM_SITES: Final = frozenset({str(SiteName.DMM), str(SiteName.R18DEV)})
_SITE_TEXT: Final = {
    str(SiteName.MGSTAGE): "MGStage",
    str(SiteName.WAYBACK_MGSTAGE): "MGStage",
    str(SiteName.WAYBACK_DMM): "DMM 存档页",
}


@dataclass(frozen=True)
class OfficialNameMatch:
    """本地系列 ``name`` (官网叫法) 就是本地系列 ``target`` (DMM 系列 ``dmm_series_id``)."""

    name: str
    target: str
    dmm_series_id: str
    dmm_name: str
    numbers: tuple[str, ...]
    """官网这么叫、DMM 又挂在这个系列下的影片."""
    total: int
    """官网这么叫、且有 DMM 系列 ID 的影片总数."""
    sure: bool
    """够自动合并; 否则进待审."""

    @property
    def reason(self) -> str:
        return (
            f"片商官网叫「{self.name}」的影片里, {self.total} 部有 DMM 系列 ID, 其中 {len(self.numbers)} 部 ({_shown(self.numbers)}) 在 DMM 系列"
            f"「{self.dmm_name}」({self.dmm_series_id}) 下: 是同一个系列在官网与 DMM 的两种叫法"
        )


def _lead(counts: Counter[str]) -> str | None:
    """票数至少是第二名 ``LEAD_FACTOR`` 倍的第一名."""
    ranked = counts.most_common(2)
    if not ranked or (len(ranked) > 1 and ranked[0][1] < LEAD_FACTOR * ranked[1][1]):
        return None
    return ranked[0][0]


def official_name_matches(films: Sequence[FilmSeriesNames], identified: Collection[str]) -> list[OfficialNameMatch]:
    """没有 DMM 系列 ID 的本地系列各对应哪个本地系列; 对不上的不列.

    ``identified``: 已从自己的影片拿到 DMM 系列 ID 的本地系列 (不再另找).
    """
    dmm_keys = {match_key(name) for film in films for name, _ in film.dmm}
    by_maker: dict[str, list[tuple[FilmSeriesNames, str, str]]] = defaultdict(list)
    own: dict[str, set[str]] = defaultdict(set)
    for film in films:
        if film.series and film.series not in identified:
            own[film.series].update(
                match_key(name) for name in film.maker.values() if same_series_name(name, film.series)
            )
        known = {(name, series_id) for name, series_id in film.dmm if series_id}
        if len({series_id for _, series_id in known}) != 1:
            continue
        dmm_name, dmm_id = min(known)
        for key in {match_key(name) for name in film.maker.values()}:
            if key:
                by_maker[key].append((film, dmm_name, dmm_id))
    found: list[OfficialNameMatch] = []
    for name, keys in sorted(own.items()):
        if not keys or match_key(name) in dmm_keys or keys & dmm_keys:
            continue
        # 同一部片的几个官网叫法各算一次会重复计数, 按番号去重
        hits = {film.number: (film, dmm_name, dmm_id) for key in keys for film, dmm_name, dmm_id in by_maker[key]}
        dmm_id = _lead(Counter(hit[2] for hit in hits.values()))
        if dmm_id is None:
            continue
        numbers = tuple(sorted(number for number, hit in hits.items() if hit[2] == dmm_id))
        target = _lead(
            Counter(
                film.series
                for film, _, hit_id in hits.values()
                if hit_id == dmm_id and film.series and film.series != name
            )
        )
        if target is None:
            continue
        dmm_name = Counter(hit[1] for hit in hits.values() if hit[2] == dmm_id).most_common(1)[0][0]
        related = names_related(name, target) or names_related(name, dmm_name)
        sure = (
            len(numbers) >= MIN_FILMS
            if related
            else len(numbers) >= MIN_FILMS_UNRELATED and len(numbers) >= SHARE_UNRELATED * len(hits)
        )
        found.append(OfficialNameMatch(name, target, dmm_id, dmm_name, numbers, len(hits), sure))
    return found


def _named_same(listed: str, series: str) -> bool:
    """DMM 的系列名 ``listed`` 与本地系列名写法相同, 或只是被打了码 (露出的字不少于一半, 不含泛指占位)."""
    left, right = match_key(listed), match_key(series)
    if not left or left == right:
        return bool(left)
    masked = sum(ch in MASK_CHARS for ch in left)
    return not _PLACEHOLDERS & set(left) and 2 * masked <= len(left) and wildcard_equal(left, right)


def named_like(series: str, listed: Sequence[SeriesRef]) -> SeriesRef | None:
    """同一家片商的系列 ``listed`` 里与本地系列同名的那个; 没有或不止一个时为 ``None``."""
    found = {ref.id: ref for ref in listed if ref.name and _named_same(ref.name, series)}
    return next(iter(found.values())) if len(found) == 1 else None


def _site_text(site: str) -> str:
    return _SITE_TEXT.get(site) or ("片商官网" if site in OFFICIAL_ACTOR_SITES else site)


def _shown(numbers: Sequence[str]) -> str:
    return "、".join(numbers[:_SHOWN]) + (" 等" if len(numbers) > _SHOWN else "")


def unresolved_reason(series: str, films: Sequence[Metadata]) -> str:
    """找不到 DMM 系列 ID 的原因, 给人看: 系列名从哪来, DMM 与 r18 有没有名下的影片. 旧 NFO 不算来源."""
    sites: dict[str, None] = {}
    listed: list[str] = []
    absent: list[str] = []
    for film in films:
        on_dmm = False
        for key, snapshot in current_sources(film.raw).items():
            site = key.split(":", 1)[0]
            on_dmm = on_dmm or site in _DMM_SITES
            name = snapshot.get("series") if isinstance(snapshot, dict) else None
            if site != SiteName.LOCAL_NFO and isinstance(name, str) and same_series_name(name, series):
                sites[_site_text(site)] = None
        (listed if on_dmm else absent).append(film.number)
    parts = [f"系列名只有 {'、'.join(sites)} 给" if sites else "现在没有网站给这个系列名"]
    if listed:
        parts.append(f"DMM 或 r18 收录了 {_shown(listed)}, 但没有挂系列")
    if absent:
        parts.append(f"DMM 与 r18 没有 {_shown(absent)} (没上架或已下架)")
    return "; ".join(parts)
