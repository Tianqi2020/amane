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
from .r18 import lookup_by_names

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


async def _r18_for(r18: R18Database | None, names: Sequence[str]) -> dict[str, list[R18Works]]:
    """名字比对键 -> r18dev 里叫这个名字的各位演员的署名作品 (同一个比对键的各写法放在一起, 不合并成一个人)."""
    if r18 is None or not names:
        return {}
    try:
        found = await lookup_by_names(r18, names)
    except Exception:
        # r18dev 没配置 / 连不上时只少一路证据 (只剩名单来源与库内作品的交集), 不挡判定.
        logger.warning("performer flag r18dev lookup failed", exc_info=True)
        return {}
    out: dict[str, list[R18Works]] = {}
    for name, works in found.items():
        out.setdefault(match_key(name), []).extend(works)
    return out


async def recompute(repo: Repository, store: ListStore, *, r18: R18Database | None = None) -> RecomputeStats:
    """重算全部影片与演员的标记. 一律全量: 演员的判定要用到她所有的出演作品 (含只在快照里、没挂到她名下的片),
    局部重算会与全量结果来回跳, 所以不分范围 (成本是读一遍影片快照, 刮削后的重算任务已合并成一个)."""
    entries = await store.load_actors()
    works = await store.load_works()
    films = [film_from_row(r.metadata_id, r.number, r.raw) for r in await repo.performer_flag_films()]
    actors = await repo.performer_flag_actors()
    r18_map = await _r18_for(r18, candidate_names(entries, actors))
    result = judge(entries, works, actors, films, r18_map)
    return await _store(repo, result, films, actors, len(r18_map))


async def _store(
    repo: Repository, result: Judgment, films: Sequence[LibraryFilm], actors: Sequence[LibraryActor], r18_actors: int
) -> RecomputeStats:
    await repo.replace_performer_flags(films=result.films, actors=result.actors)
    stats = RecomputeStats(films_judged=len(films), actors_judged=len(actors), r18_actors=r18_actors)
    for flag in result.films.values():
        stats.films[f"{flag.level}{'' if flag.prompted else ':silent'}"] += 1
    for flag in result.actors.values():
        stats.actors[f"{flag.level}{'' if flag.prompted else ':silent'}"] += 1
    return stats
