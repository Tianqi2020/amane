"""变性/伪娘类演员标记 (fork): 读取判定输入、整批替换判定结果、按对象取标记. 判定算法在 ``amane.performer_flag.judge``."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func
from sqlmodel import col, select

from ...build_info import code_version
from ...performer_flag.judge import Flag, LibraryActor
from ..models import Actor, ActorAlias, Metadata
from ..performer_flag_models import ActorPerformerFlag, MoviePerformerFlag
from .base import RepositoryMixinBase, chunks

_PAGE = 300


@dataclass(frozen=True, slots=True)
class FilmRow:
    metadata_id: int
    number: str
    raw: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class StoredFlag:
    subject_id: int
    level: str
    prompted: bool
    categories: list[str]
    category_conflict: bool
    evidence: list[dict[str, Any]]
    category_bases: list[dict[str, Any]]
    judged_at: datetime


@dataclass(frozen=True, slots=True)
class FlagCounts:
    by_level: dict[str, int] = field(default_factory=dict)


def _stored(row: MoviePerformerFlag | ActorPerformerFlag, subject_id: int) -> StoredFlag:
    return StoredFlag(
        subject_id=subject_id,
        level=row.level,
        prompted=row.prompted,
        categories=list(row.categories),
        category_conflict=row.category_conflict,
        evidence=list(row.evidence),
        category_bases=list(row.category_bases),
        judged_at=row.judged_at,
    )


class PerformerFlagsRepoMixin(RepositoryMixinBase):
    async def performer_flag_films(self, metadata_ids: Sequence[int] | None = None) -> list[FilmRow]:
        """判定输入里的影片 (全库或指定的); 分页读, 不一次读入全部 ``raw``."""
        out: list[FilmRow] = []
        async with self._session() as session:
            if metadata_ids is not None:
                id_list = sorted({int(i) for i in metadata_ids})
                for chunk in chunks(id_list):
                    stmt = select(col(Metadata.id), col(Metadata.number), col(Metadata.raw)).where(
                        col(Metadata.id).in_(chunk)
                    )
                    out.extend(FilmRow(i, n, r) for i, n, r in (await session.exec(stmt)).all() if i is not None)
                return out
            after = 0
            while True:
                stmt = (
                    select(col(Metadata.id), col(Metadata.number), col(Metadata.raw))
                    .where(col(Metadata.id) > after)
                    .order_by(col(Metadata.id))
                    .limit(_PAGE)
                )
                rows = (await session.exec(stmt)).all()
                if not rows:
                    return out
                out.extend(FilmRow(i, n, r) for i, n, r in rows if i is not None)
                after = rows[-1][0]

    async def performer_flag_actors(self) -> list[LibraryActor]:
        async with self._session() as session:
            actors = (await session.exec(select(col(Actor.id), col(Actor.name)))).all()
            aliases: dict[int, list[str]] = {}
            for actor_id, name in (await session.exec(select(col(ActorAlias.actor_id), col(ActorAlias.name)))).all():
                aliases.setdefault(actor_id, []).append(name)
        return [LibraryActor(i, n, tuple(aliases.get(i, ()))) for i, n in actors if i is not None]

    async def replace_performer_flags(
        self, *, films: Mapping[int, Flag], actors: Mapping[int, Flag]
    ) -> tuple[int, int]:
        """整批替换全部标记 (同一个事务: 先清空再写); 返回 (影片标记行数, 演员标记行数)."""
        stamp = datetime.now(UTC)
        version = code_version()
        async with self._write_session() as session:
            await session.exec(delete(MoviePerformerFlag))  # type: ignore[call-overload]
            await session.exec(delete(ActorPerformerFlag))  # type: ignore[call-overload]
            for subject_id, flag in films.items():
                session.add(
                    MoviePerformerFlag(metadata_id=subject_id, judged_at=stamp, code_version=version, **_columns(flag))
                )
            for subject_id, flag in actors.items():
                session.add(
                    ActorPerformerFlag(actor_id=subject_id, judged_at=stamp, code_version=version, **_columns(flag))
                )
            await session.commit()
        return len(films), len(actors)

    async def movie_performer_flags(self, metadata_ids: Sequence[int]) -> dict[int, StoredFlag]:
        out: dict[int, StoredFlag] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(set(metadata_ids))):
                rows = (
                    await session.exec(select(MoviePerformerFlag).where(col(MoviePerformerFlag.metadata_id).in_(chunk)))
                ).all()
                out.update({r.metadata_id: _stored(r, r.metadata_id) for r in rows})
        return out

    async def actor_performer_flags(self, actor_ids: Sequence[int]) -> dict[int, StoredFlag]:
        out: dict[int, StoredFlag] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(set(actor_ids))):
                rows = (
                    await session.exec(select(ActorPerformerFlag).where(col(ActorPerformerFlag.actor_id).in_(chunk)))
                ).all()
                out.update({r.actor_id: _stored(r, r.actor_id) for r in rows})
        return out

    async def performer_flag_counts(self) -> tuple[dict[str, int], dict[str, int]]:
        """(影片, 演员) 各等级的标记数 (只数提示的: ``prompted``)."""
        async with self._session() as session:
            movies = (
                await session.exec(
                    select(col(MoviePerformerFlag.level), func.count()).group_by(col(MoviePerformerFlag.level))
                )
            ).all()
            actors = (
                await session.exec(
                    select(col(ActorPerformerFlag.level), func.count()).group_by(col(ActorPerformerFlag.level))
                )
            ).all()
        return dict(movies), dict(actors)


def _columns(flag: Flag) -> dict[str, Any]:
    return {
        "level": str(flag.level),
        "prompted": flag.prompted,
        "categories": [str(c) for c in flag.categories],
        "category_conflict": flag.category_conflict,
        "evidence": flag.evidence,
        "category_bases": [
            {"source": b.source, "text": b.text, "category": str(b.category)} for b in flag.category_bases
        ],
    }
