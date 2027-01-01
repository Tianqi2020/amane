"""(fork) 撤销或改判一条标签映射之后, 把影片上因它换掉 (或丢掉) 的标签按现在的判定改回来.

收敛任务只看影片现有的标签, 映射过的原写法已经不在上面, 改了映射后它算不回来. 这里按两处记录找回原写法:

- 收敛任务的改前改后记录 (``db/raw_archive.py``), 只认「之后标签没被重写过」的: 从那条记录起, 每条改动的改前等于上一条的改后,
  最后一条的改后等于现有标签. 重刮重写标签不一定留记录, 链子对不上就不用那条记录.
- 标签字段当前取的那一站快照里的原文 (映射之后才刮的片没有改动记录). 旧 NFO 快照不算依据.

再按改映射前后的判定各算一次, 只动这条映射带来的那几个标签; 别的在线来源仍然得出同一结果的不删.

用法: 改映射行之前 ``prepare_revert``, 改完 ``restore_film_tags``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass

import structlog

from ..config import HotSettings, NfoConfig
from ..db.models import FacetKind, TaskType
from ..db.raw_archive import read_field_changes_of
from ..db.repo_types import FacetRename, MetadataFacetChange, TagFilmRaw
from ..db.repository import Repository
from ..enums import Language
from ..parsing.generated_tags import NfoTagRules, clean_imported_tags
from ..parsing.genre_canon import genre_key
from .genre_canon import GenreCanonService, tag_target

__all__ = ["MappingRevert", "prepare_revert", "restore_film_tags", "revert_renames"]

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class _Record:
    """一条收敛改动里这部片丢掉的一个原写法."""

    original: str
    before: tuple[str, ...]
    after: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Change:
    """这部片标签的一条改动记录."""

    before: list[str]
    after: list[str]
    converged: bool


@dataclass(frozen=True, slots=True)
class MappingRevert:
    """改映射前取好的东西: 受影响的比对键、判定口径、找回原写法的记录与改之前各原写法判成什么."""

    keys: frozenset[str]
    target: Language
    rule_sets: tuple[NfoTagRules, ...]
    raw_names: dict[str, list[str]]
    records: dict[int, list[_Record]]
    films: list[TagFilmRaw]
    old: dict[str, tuple[str, ...]]


def _history() -> dict[int, list[_Change]]:
    """每部片标签的改动记录, 旧的在前."""
    out: dict[int, list[_Change]] = {}
    for row in read_field_changes_of("metadata", "tags"):
        metadata_id, before, after = row.get("subject_id"), row.get("before"), row.get("after")
        if not isinstance(metadata_id, int) or not isinstance(before, list) or not isinstance(after, list):
            continue
        converged = row.get("source") == TaskType.GENRE_CANONICALIZE.value
        out.setdefault(metadata_id, []).append(_Change(before, after, converged))
    return out


def _dropped(change: _Change, keys: frozenset[str]) -> list[str]:
    if not change.converged:
        return []
    return [name for name in change.before if name not in change.after and genre_key(name) in keys]


def _still_valid(changes: Sequence[_Change], tags: Sequence[str], keys: frozenset[str]) -> list[_Record]:
    """从现有标签往回接改动记录, 接得上的那一段里丢掉原写法的记录."""
    out: list[_Record] = []
    expected = sorted(tags)
    for change in reversed(changes):
        if sorted(change.after) != expected:
            break
        out.extend(_Record(name, tuple(change.before), tuple(change.after)) for name in _dropped(change, keys))
        expected = sorted(change.before)
    return out


def _service(repo: Repository, target: Language, rule_sets: Sequence[NfoTagRules]) -> GenreCanonService:
    return GenreCanonService(repo, target, rule_sets, record_unknown=False, lookup_only=True)


async def _judge(
    repo: Repository, target: Language, rule_sets: Sequence[NfoTagRules], names: Collection[str]
) -> dict[str, tuple[str, ...]]:
    """每个写法按库里当前的映射会落成哪些标签. 不联网、不记待判."""
    service = _service(repo, target, rule_sets)
    ordered = sorted(set(names))
    await service.resolve(ordered)
    return {name: tuple(service.apply([name])) for name in ordered}


def _spellings(films: Sequence[TagFilmRaw], wanted: frozenset[str], rule_sets: Sequence[NfoTagRules]) -> set[str]:
    """影片上现有的、快照原文里的 (含清洗拆出的, 如「X·4P」拆开的两个) 写法里, 键在 ``wanted`` 里的."""
    return {
        n
        for film in films
        for n in [*film.online_raw_tags, *clean_imported_tags(film.online_raw_tags, rule_sets, film.number), *film.tags]
        if genre_key(n) in wanted
    }


async def prepare_revert(repo: Repository, hot: HotSettings, keys: Collection[str]) -> MappingRevert:
    """改映射行之前调. 判定口径与收敛任务一致."""
    wanted = frozenset(keys)
    target = tag_target(hot)
    rule_sets: tuple[NfoTagRules, ...] = (hot.nfo.tags, NfoConfig().tags)
    raw_names = {genre_key(row.source_name): list(row.raw_names) for row in await repo.list_genre_mappings()}
    history = await asyncio.to_thread(_history)
    dropped = {mid for mid, changes in history.items() if any(_dropped(c, wanted) for c in changes)}
    # 影片上现有的、或快照里写着这些键的原写法.
    rows = await repo.get_genre_mappings(list(wanted))
    names = {row.source_name for row in rows.values()}
    old = await _judge(repo, target, rule_sets, names)
    results = {genre_key(n) for outputs in old.values() for n in outputs}
    carriers = await repo.list_tag_films_by_keys(set(wanted) | results)
    seen = {film.metadata_id for film in carriers}
    films = carriers + await repo.list_tag_films([mid for mid in dropped if mid not in seen])
    records = {
        film.metadata_id: valid
        for film in films
        if (valid := _still_valid(history.get(film.metadata_id, ()), film.tags, wanted))
    }
    spellings = _spellings(films, wanted, rule_sets)
    spellings.update(r.original for valid in records.values() for r in valid)
    old.update(await _judge(repo, target, rule_sets, spellings - old.keys()))
    return MappingRevert(wanted, target, rule_sets, raw_names, records, films, old)


async def restore_film_tags(repo: Repository, revert: MappingRevert) -> list[MetadataFacetChange]:
    """改映射行之后调: 按现在的判定改影片标签, 返回实际改了的 (``after`` 是改前, ``before`` 是改后).

    用户锁住标签的片由 ``set_film_tags`` 跳过并记进「锁住未改」.
    """
    service = _service(repo, revert.target, revert.rule_sets)

    def cleaned(names: Sequence[str], film: TagFilmRaw) -> list[str]:
        return service.clean(names, film.number, film.makers, revert.raw_names)

    others: dict[int, list[str]] = {}
    for film in revert.films:
        # 这部片别处还有什么能得出同一结果: 在线快照原文、改动前的其它标签、JavLibrary 类别名.
        names = [*cleaned(film.online_raw_tags, film), *(name for _, name in film.genre_codes)]
        names.extend(n for r in revert.records.get(film.metadata_id, ()) for n in r.before)
        others[film.metadata_id] = [n for n in names if genre_key(n) not in revert.keys]
    originals = set(revert.old)
    new = await _judge(
        repo, revert.target, revert.rule_sets, originals | {n for names in others.values() for n in names}
    )

    changes: list[MetadataFacetChange] = []
    for film in revert.films:
        records = revert.records.get(film.metadata_id, [])
        raw = {n for n in cleaned(film.source_raw_tags, film) if genre_key(n) in revert.keys}
        justified = {out for n in others[film.metadata_id] for out in new[n]}
        tags = list(film.tags)
        for name in sorted(originals & (raw | {r.original for r in records})):
            old, now = revert.old[name], new[name]
            if old == now or not set(old) <= set(tags):
                continue
            recorded = any(r.original == name for r in records)
            if old:
                # 改动记录要对得上 (那次确实换成了这个结果); 没有记录的靠标签来源站的快照原文.
                if name not in raw and not any(r.original == name and set(old) <= set(r.after) for r in records):
                    continue
            elif not recorded:
                continue  # 丢掉的标签只按记录加回
            gone = [t for t in old if t not in now and t not in justified]
            # 只有快照原文、而旧结果别处本来就得得出: 看不出这部片的标签是从这个写法来的, 不加.
            if not gone and not recorded:
                continue
            at = min((tags.index(t) for t in gone), default=len(tags))
            tags = [t for t in tags if t not in gone]
            tags[at:at] = [t for t in now if t not in tags]
        if tags != film.tags:
            changes.append(MetadataFacetChange(metadata_id=film.metadata_id, before=tags, after=film.tags))
    applied = await repo.set_film_tags(changes, source="manual") if changes else []
    logger.info("genre mapping change restored film tags", keys=sorted(revert.keys), changed=len(applied))
    return applied


def revert_renames(applied: Sequence[MetadataFacetChange]) -> list[tuple[list[FacetRename], set[int]]]:
    """还原对应的 NFO 改动, 改法一样的影片并成一份."""
    groups: dict[tuple[tuple[str, ...], tuple[str, ...]], set[int]] = {}
    for change in applied:
        gone = tuple(n for n in change.after if n not in change.before)
        back = tuple(n for n in change.before if n not in change.after)
        groups.setdefault((gone, back), set()).add(change.metadata_id)
    out: list[tuple[list[FacetRename], set[int]]] = []
    for (gone, back), ids in groups.items():
        if len(gone) == 1 and back:
            renames = [FacetRename(kind=FacetKind.TAG, old=gone[0], new=back[0], extra=list(back[1:]))]
        else:
            renames = [FacetRename(kind=FacetKind.TAG, old=n, new="") for n in gone]
            renames += [FacetRename(kind=FacetKind.TAG, old="", new=n) for n in back]
        out.append((renames, ids))
    return out
