"""重算标记: 读名单来源库与库内影片 / 演员, 判定后整批替换主库里的标记."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from ..utils.name_key import match_key
from .judge import Judgment, LibraryActor, LibraryFilm, R18Works, candidate_names, judge
from .library import film_from_row
from .r18 import lookup_by_names, merge_for_actor

if TYPE_CHECKING:
    from ..crawlers.r18dev import R18Database
    from ..db.repository import Repository
    from .store import ListStore

logger = structlog.get_logger()


@dataclass
class RecomputeStats:
    films: Counter[str] = field(default_factory=Counter)
    actors: Counter[str] = field(default_factory=Counter)
    films_judged: int = 0
    actors_judged: int = 0
    r18_actors: int = 0
    """去 r18dev 查过署名作品的演员数."""

    def as_dict(self) -> dict[str, object]:
        return {
            "films": dict(self.films),
            "actors": dict(self.actors),
            "films_judged": self.films_judged,
            "actors_judged": self.actors_judged,
            "r18_actors": self.r18_actors,
        }


async def _r18_for(r18: R18Database | None, names: Sequence[str]) -> dict[str, R18Works]:
    """名字比对键 -> r18dev 署名作品 (同一个比对键的各写法合并)."""
    if r18 is None or not names:
        return {}
    try:
        found = await lookup_by_names(r18, names)
    except Exception:
        # r18dev 没配置 / 连不上时只少一路证据 (只剩名单来源与库内作品的交集), 不挡判定.
        logger.warning("performer flag r18dev lookup failed", exc_info=True)
        return {}
    grouped: dict[str, list[str]] = {}
    for name in found:
        grouped.setdefault(match_key(name), []).append(name)
    out: dict[str, R18Works] = {}
    for mk, group in grouped.items():
        merged = merge_for_actor(group, found)
        if merged is not None:
            out[mk] = merged
    return out


async def recompute(
    repo: Repository,
    store: ListStore,
    *,
    r18: R18Database | None = None,
    metadata_ids: Sequence[int] = (),
    actor_ids: Sequence[int] = (),
) -> RecomputeStats:
    """重算标记; ``metadata_ids`` / ``actor_ids`` 给出时只重算这些影片与演员及其关联的 (演员的判定用到他的全部出演作品, 一并读入)."""
    entries = await store.load_actors()
    works = await store.load_works()
    if not metadata_ids and not actor_ids:
        films = [film_from_row(r.metadata_id, r.number, r.raw) for r in await repo.performer_flag_films(None)]
        actors = await repo.performer_flag_actors()
        film_scope: list[int] | None = None
        actor_scope: list[int] | None = None
    else:
        related_actors, film_ids = await repo.performer_flag_related(metadata_ids, actor_ids)
        films = [film_from_row(r.metadata_id, r.number, r.raw) for r in await repo.performer_flag_films(film_ids)]
        wanted = set(related_actors)
        actors = [a for a in await repo.performer_flag_actors() if a.actor_id in wanted]
        film_scope = film_ids
        actor_scope = sorted(wanted)
    r18_map = await _r18_for(r18, candidate_names(entries, actors))
    result = judge(entries, works, actors, films, r18_map)
    return await _store(repo, result, films, actors, film_scope, actor_scope, len(r18_map))


async def _store(
    repo: Repository,
    result: Judgment,
    films: Sequence[LibraryFilm],
    actors: Sequence[LibraryActor],
    film_scope: list[int] | None,
    actor_scope: list[int] | None,
    r18_actors: int,
) -> RecomputeStats:
    scoped_films = (
        result.films if film_scope is None else {i: f for i, f in result.films.items() if i in set(film_scope)}
    )
    await repo.replace_performer_flags(
        films=scoped_films, actors=result.actors, film_scope=film_scope, actor_scope=actor_scope
    )
    stats = RecomputeStats(
        films_judged=len(films) if film_scope is None else len(film_scope),
        actors_judged=len(actors),
        r18_actors=r18_actors,
    )
    for flag in scoped_films.values():
        stats.films[f"{flag.level}{'' if flag.prompted else ':silent'}"] += 1
    for flag in result.actors.values():
        stats.actors[f"{flag.level}{'' if flag.prompted else ':silent'}"] += 1
    return stats
