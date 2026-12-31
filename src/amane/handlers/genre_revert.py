"""(fork) 撤销一条标签映射之后, 把影片上因它换掉 (或丢掉) 的标签还原.

收敛任务只看影片现有的标签, 映射过的原写法已经不在上面, 撤销映射后它算不回来. 这里按两处记录找回原写法:
收敛任务的改前改后记录 (``db/raw_archive.py``), 以及各站原始快照里的标签原文 (映射之后才刮的片没有改动记录).
再按撤销前后的判定各算一次, 只动这条映射带来的那几个标签; 别的来源仍然得出同一结果的不删.

用法: 改映射行之前 ``prepare_revert``, 改完 ``restore_film_tags``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass

import structlog

from ..config import NfoConfig
from ..db.models import FacetKind, TaskType
from ..db.raw_archive import read_field_changes_of
from ..db.repo_types import FacetRename, MetadataFacetChange, TagFilmRaw
from ..db.repository import Repository
from ..enums import Language
from ..parsing.genre_canon import genre_key
from .genre_canon import GenreCanonService

__all__ = ["MappingRevert", "prepare_revert", "restore_film_tags", "revert_renames"]

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class _Record:
    """一条收敛改动里这部片丢掉的一个原写法."""

    original: str
    before: tuple[str, ...]
    after: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MappingRevert:
    """撤销前取好的东西: 受影响的比对键、目标语言、找回原写法的记录与撤销前各原写法判成什么."""

    keys: frozenset[str]
    target: Language
    records: dict[int, list[_Record]]
    films: list[TagFilmRaw]
    old: dict[str, tuple[str, ...]]


def _recorded(keys: frozenset[str]) -> dict[int, list[_Record]]:
    out: dict[int, list[_Record]] = {}
    for row in read_field_changes_of("metadata", "tags", TaskType.GENRE_CANONICALIZE.value):
        metadata_id, before, after = row.get("subject_id"), row.get("before"), row.get("after")
        if not isinstance(metadata_id, int) or not isinstance(before, list) or not isinstance(after, list):
            continue
        for name in before:
            if name not in after and genre_key(name) in keys:
                out.setdefault(metadata_id, []).append(_Record(name, tuple(before), tuple(after)))
    return out


def _cleaned(service: GenreCanonService, names: Sequence[str], film: TagFilmRaw) -> list[str]:
    return service.clean(names, film.number, film.makers)


async def _judge(repo: Repository, target: Language, names: Collection[str]) -> dict[str, tuple[str, ...]]:
    """每个写法按库里当前的映射会落成哪些标签. 不联网、不记待判."""
    service = GenreCanonService(repo, target, [NfoConfig().tags], record_unknown=False, lookup_only=True)
    ordered = sorted(set(names))
    await service.resolve(ordered)
    return {name: tuple(service.apply([name])) for name in ordered}


async def prepare_revert(repo: Repository, target: Language, keys: Collection[str]) -> MappingRevert:
    """改映射行之前调."""
    wanted = frozenset(keys)
    records = await asyncio.to_thread(_recorded, wanted)
    names = {r.original for rows in records.values() for r in rows}
    # 影片上现有的、或快照里写着这些键的原写法.
    rows = await repo.get_genre_mappings(list(wanted))
    names.update(row.source_name for row in rows.values())
    old = await _judge(repo, target, names)
    results = {genre_key(n) for outputs in old.values() for n in outputs}
    carriers = await repo.list_tag_films_by_keys(set(wanted) | results)
    seen = {film.metadata_id for film in carriers}
    films = carriers + await repo.list_tag_films([mid for mid in records if mid not in seen])
    raw_names = {n for film in films for n in [*film.raw_tags, *film.tags] if genre_key(n) in wanted}
    old.update(await _judge(repo, target, raw_names - old.keys()))
    return MappingRevert(wanted, target, records, films, old)


async def restore_film_tags(repo: Repository, revert: MappingRevert) -> list[MetadataFacetChange]:
    """改映射行之后调: 按现在的判定改影片标签, 返回实际改了的 (``after`` 是改前, ``before`` 是改后).

    用户锁住标签的片由 ``set_film_tags`` 跳过并记进「锁住未改」.
    """
    service = GenreCanonService(repo, revert.target, [NfoConfig().tags], record_unknown=False, lookup_only=True)
    others: dict[int, list[str]] = {}
    for film in revert.films:
        # 这部片别处还有什么能得出同一结果: 快照原文、改动前的其它标签、JavLibrary 类别名.
        names = [*_cleaned(service, film.raw_tags, film), *(name for _, name in film.genre_codes)]
        names.extend(n for r in revert.records.get(film.metadata_id, ()) for n in r.before)
        others[film.metadata_id] = [n for n in names if genre_key(n) not in revert.keys]
    originals = set(revert.old)
    new = await _judge(repo, revert.target, originals | {n for names in others.values() for n in names})

    changes: list[MetadataFacetChange] = []
    for film in revert.films:
        records = revert.records.get(film.metadata_id, [])
        raw = {n for n in _cleaned(service, film.raw_tags, film) if genre_key(n) in revert.keys}
        justified = {out for n in others[film.metadata_id] for out in new[n]}
        tags = list(film.tags)
        for name in sorted(originals & (raw | {r.original for r in records})):
            old, now = revert.old[name], new[name]
            if old == now or not set(old) <= set(tags):
                continue
            if old:
                # 改动记录要对得上 (那次确实换成了这个结果); 没有记录的靠快照原文.
                if name not in raw and not any(r.original == name and set(old) <= set(r.after) for r in records):
                    continue
            elif not any(r.original == name for r in records):
                continue  # 丢掉的标签只按记录加回: 快照里有不代表标签字段当时取的是这一站
            gone = [t for t in old if t not in now and t not in justified]
            # 只有快照原文、而旧结果别处本来就得得出: 看不出这部片的标签是从这个写法来的, 不加.
            if not gone and not any(r.original == name for r in records):
                continue
            at = min((tags.index(t) for t in gone), default=len(tags))
            tags = [t for t in tags if t not in gone]
            tags[at:at] = [t for t in now if t not in tags]
        if tags != film.tags:
            changes.append(MetadataFacetChange(metadata_id=film.metadata_id, before=tags, after=film.tags))
    applied = await repo.set_film_tags(changes, source="manual") if changes else []
    logger.info("genre mapping revert restored film tags", keys=sorted(revert.keys), changed=len(applied))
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
