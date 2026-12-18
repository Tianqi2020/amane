"""社区记载的取得与对照.

- 影片: 只对 FC2 番号按需反查 (界面打开详情时调用), 结果入 ``community-cast.db``.
- 艺名对照 (第二层, 读取时现算): 站内出演者的主名与别名逐个去对演员库 (展示名或别名, 精确相等);
  对得上一位非男演员的写法才算艺名并链到那位演员, 同名多人不链; 对不上的多半是卖家起的噱头名, 原样显示.
- 演员页: 素人系総合 wiki 演员页列的 FC2 作品 (演员快照里已有, 不请求) 与本库里链到这位演员的作品.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..aggregate.stale import current_sources
from ..crawlers.parsing import fc2_article_id, fc2_number
from ..crawlers.sites.fc2cmadb import CastState, CommunityActress, FC2CMADBCrawler
from ..enums import ActorGender, SiteName
from .store import STORED_STATES, CommunityCastStore, FilmCastRecord

if TYPE_CHECKING:
    from ..db.repository import Repository

SITE = str(SiteName.FC2PPVDB)
WIKI_SITE = "sougouwiki"
REFRESH_AFTER = timedelta(days=30)
"""记录超过这么久, 打开详情时再查一次; 站内关联会随网友编辑变化."""


def film_key(number: str) -> str | None:
    """库内 FC2 写法 ``FC2-<id>``; 不是 FC2 番号时 ``None``."""
    article_id = fc2_article_id(number)
    return fc2_number(article_id, ppv=False) if article_id is not None else None


def is_due(record: FilmCastRecord | None, now: datetime) -> bool:
    if record is None:
        return True
    try:
        fetched = datetime.fromisoformat(record.fetched_at)
    except ValueError:
        return True
    return now - fetched >= REFRESH_AFTER


@dataclass(frozen=True)
class RefreshOutcome:
    attempt: CastState
    """这次请求的结论 (含没登录 / 登录过期)."""
    record: FilmCastRecord | None
    """入库后的当前记录; 这次没取到站点结论时是原有记录 (可能没有)."""


async def refresh_film(crawler: FC2CMADBCrawler, store: CommunityCastStore, number: str) -> RefreshOutcome | None:
    """反查一部作品并入库; 不是 FC2 番号时 ``None``. 请求出错 (``SourceError`` / ``RequestError``) 原样抛给调用方, 旧记录不动."""
    key = film_key(number)
    if key is None:
        return None
    cast = await crawler.community_actresses(key)
    if cast is None:
        return None
    if cast.state in STORED_STATES:
        return RefreshOutcome(cast.state, await store.save(key, SITE, cast.state, cast.url, cast.actresses))
    return RefreshOutcome(cast.state, await store.get(key, SITE))


@dataclass(frozen=True)
class NameMatch:
    written: str
    """站内写法 (主名或别名)."""
    actor_id: int


@dataclass(frozen=True)
class ActressView:
    actress: CommunityActress
    matches: tuple[NameMatch, ...]
    """对上演员库的写法 (一位演员只记一次, 先主名后别名)."""
    ambiguous: tuple[str, ...]
    """对上同名多人、没链的写法."""


def _names(actress: CommunityActress) -> list[str]:
    return list(dict.fromkeys(n for n in (actress.name, *actress.aliases) if n))


async def match_actresses(repo: Repository, actresses: Sequence[CommunityActress]) -> list[ActressView]:
    found = await repo.actor_entities_with_ambiguity([n for a in actresses for n in _names(a)])
    views: list[ActressView] = []
    for actress in actresses:
        matches: list[NameMatch] = []
        ambiguous: list[str] = []
        seen: set[int] = set()
        for name in _names(actress):
            hit = found.get(name)
            if hit is None:
                continue
            ids, gender, is_ambiguous = hit
            if is_ambiguous or len(ids) != 1:
                ambiguous.append(name)
                continue
            if gender is ActorGender.MALE:
                continue
            (actor_id,) = ids
            if actor_id not in seen:
                seen.add(actor_id)
                matches.append(NameMatch(written=name, actor_id=actor_id))
        views.append(ActressView(actress=actress, matches=tuple(matches), ambiguous=tuple(ambiguous)))
    return views


@dataclass(frozen=True)
class WikiFc2Works:
    numbers: tuple[str, ...]
    source_url: str | None
    fetched_at: str | None


def wiki_fc2_works(raw: dict[str, Any] | None) -> WikiFc2Works | None:
    """演员快照里 sougouwiki 页列的 FC2 作品 (``FC2-<id>``, 保持页面顺序去重); 没有快照或没有 FC2 作品时 ``None``."""
    snapshot = current_sources(raw).get(WIKI_SITE)
    if not isinstance(snapshot, dict):
        return None
    numbers = snapshot.get("film_numbers")
    if not isinstance(numbers, list):
        return None
    keys = [k for k in (film_key(n) for n in numbers if isinstance(n, str)) if k is not None]
    if not keys:
        return None
    url, fetched = snapshot.get("source_url"), snapshot.get("fetched_at")
    return WikiFc2Works(
        numbers=tuple(dict.fromkeys(keys)),
        source_url=url if isinstance(url, str) else None,
        fetched_at=fetched if isinstance(fetched, str) else None,
    )


@dataclass(frozen=True)
class LinkedFilm:
    record: FilmCastRecord
    actress: CommunityActress
    written: str


def films_linked_to(records: Iterable[FilmCastRecord], actor_names: Iterable[str]) -> list[LinkedFilm]:
    """本库记录里出演者写法 (主名或别名) 与这位演员的名字之一相等的作品; 与 ``match_actresses`` 同一口径 (精确相等)."""
    names = {n for n in actor_names if n}
    linked: list[LinkedFilm] = []
    for record in records:
        for actress in record.actresses:
            hit = next((n for n in _names(actress) if n in names), None)
            if hit is not None:
                linked.append(LinkedFilm(record=record, actress=actress, written=hit))
                break
    return linked


def utcnow() -> datetime:
    return datetime.now(UTC)
