"""重算标记: 读名单来源库与库内影片 / 演员, 判定后整批替换主库里的标记."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import weakref
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..crawlers.r18dev_version import r18_fingerprint  # (fork)
from ..utils.name_key import match_key
from .judge import FlagRules, Judgment, LibraryActor, LibraryFilm, R18Works, candidate_names, judge
from .library import film_from_row
from .r18 import lookup_by_names

if TYPE_CHECKING:
    from ..crawlers.r18dev import R18Database
    from ..db.repos.performer_flags import FilmRow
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
    digest: str = ""
    """这次判定的输入 (名单、库内影片与演员、阈值) 的摘要; 下次输入摘要相同就不重算 (见 ``recompute`` 的 ``last_digest``)."""
    unchanged: bool = False
    """输入与 ``last_digest`` 一样, 没有重算也没有改标记表."""

    def as_dict(self) -> dict[str, object]:
        return {
            "films": dict(self.films),
            "actors": dict(self.actors),
            "films_judged": self.films_judged,
            "actors_judged": self.actors_judged,
            "r18_actors": self.r18_actors,
            "unchanged": self.unchanged,
        }


async def _r18_for(r18: R18Database | None, names: Sequence[str]) -> dict[str, list[R18Works]]:
    """名字比对键 -> r18dev 里叫这个名字的各位演员的署名作品 (同一个比对键的各写法放在一起, 不合并成一个人).

    (fork) 配置了 r18dev 却查不到时抛错: 这次不重算, 原判定保持不变."""
    if r18 is None or not names:
        return {}
    try:
        found = await lookup_by_names(r18, names)
    except Exception as exc:  # (fork) 少一路证据的结果会整份替换原判定, 宁可这次不算
        logger.warning("performer flag r18dev lookup failed", exc_info=True)
        raise RuntimeError(f"r18dev 读不出, 演员类别这次没有重算, 原判定不变 ({failures.reason_of(exc)})") from exc
    out: dict[str, list[R18Works]] = {}
    for name, works in found.items():
        out.setdefault(match_key(name), []).extend(works)
    return out


_RECOMPUTE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _recompute_lock() -> asyncio.Lock:
    """同一事件循环里同一时刻只算一个重算 (同步后的重算与刮削后的重算不会交错, 晚完成的不会用旧名单覆盖新结果).

    按循环懒建: 模块级的 ``asyncio.Lock`` 会绑定第一次争用时的循环, 换了循环 (测试各自起循环) 再争用会 ``RuntimeError``.
    """
    loop = asyncio.get_running_loop()
    lock = _RECOMPUTE_LOCKS.get(loop)
    if lock is None:
        lock = _RECOMPUTE_LOCKS[loop] = asyncio.Lock()
    return lock


async def _load_films(repo: Repository) -> list[LibraryFilm]:
    """分页读影片并逐页转成判定输入: 转换 (JSON 快照里挑署名与类目, 占用 CPU) 放线程跑, 原始快照转完即丢."""
    films: list[LibraryFilm] = []
    async for page in repo.performer_flag_film_pages():
        films.extend(await asyncio.to_thread(_convert_page, page))
    return films


def _convert_page(page: Sequence[FilmRow]) -> list[LibraryFilm]:
    return [film_from_row(r.metadata_id, r.number, _parse_raw(r.raw)) for r in page]


def _parse_raw(text: str | None) -> dict[str, object] | None:
    if not text:
        return None
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else None


def _canonical(value: object) -> object:
    """判定输入的规范形态 (集合排序、数据类转字典), 用来算摘要; 与进程内的哈希随机化无关."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _canonical(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict | Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, set | frozenset):
        return sorted((_canonical(v) for v in value), key=repr)
    if isinstance(value, list | tuple):
        return [_canonical(v) for v in value]
    return value if isinstance(value, str | int | float | bool | type(None)) else str(value)


def inputs_digest(*parts: object) -> str:
    """判定输入的摘要 (名单来源、库内影片 / 演员、阈值): 与上次一样就不必重算, 结果必然相同."""
    text = json.dumps([_canonical(p) for p in parts], ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


async def recompute(
    repo: Repository,
    store: ListStore,
    *,
    r18: R18Database | None = None,
    on_locked: Callable[[], None] | None = None,
    rules: FlagRules | None = None,
    last_digest: str | None = None,
) -> RecomputeStats:
    """重算全部影片与演员的标记. 一律全量: 演员的判定要用到她所有的出演作品 (含只在快照里、没挂到她名下的片),
    局部重算会与全量结果来回跳, 所以不分范围 (成本由「最短间隔」限制, 见 ``auto``). 拿到锁之后才读名单与影片.

    ``on_locked``: 拿到锁之后、读名单与影片之前调用 (重算任务在这里认领「待重算」标记: 之后的变动会重新记标记, 下一轮再算).
    ``last_digest``: 上次重算的输入摘要; 这次读到的输入摘要与它相同就直接返回 (``unchanged``), 不判定、不改标记表.
    刮削与改别名只要碰过演员就记「待重算」, 但多数时候并没有改变判定要用的任何东西 (实测每 10 分钟一次、结果完全相同).
    """
    async with _recompute_lock():
        if on_locked is not None:
            on_locked()
        entries = await store.load_actors()
        works = await store.load_works()
        films = await _load_films(repo)
        actors = await repo.performer_flag_actors()
        # (fork) r18dev 数据包的内容进摘要: 每次导入库指纹都会变. 指纹查不到时不跳过.
        package = await r18_fingerprint(r18) if r18 is not None else None
        # (fork) 摘要与名字比对放线程 (输入都是本次刚读出的, 没有别处改它们): 在事件循环上算要停好几秒.
        digest = await asyncio.to_thread(
            inputs_digest, entries, works, actors, films, rules or FlagRules(), r18 is not None, package
        )
        if last_digest is not None and digest == last_digest and (r18 is None or package is not None):
            return RecomputeStats(films_judged=len(films), actors_judged=len(actors), digest=digest, unchanged=True)
        r18_map = await _r18_for(r18, await asyncio.to_thread(candidate_names, entries, actors))
        result = await asyncio.to_thread(judge, entries, works, actors, films, r18_map, rules)
        stats = await _store(repo, result, films, actors, len(r18_map))
        stats.digest = digest
        return stats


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
