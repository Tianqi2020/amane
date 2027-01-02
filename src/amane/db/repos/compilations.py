"""合集识别 (fork): 读判定输入, 整批替换结果, 用户修改. 判定算法在 ``amane.compilation.judge``."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import ColumnElement, Text, delete, func, null, type_coerce, update
from sqlalchemy.orm import QueryableAttribute, defer, load_only
from sqlmodel import col, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.special_edition import COMPILATION_TAG, is_compilation
from ...compilation.kinds import TAG_LEVELS, CompilationKind, LinkBasis, LinkLevel
from ...compilation.models import USER_ONLY, CompilationFilm, Judgment, Link, UserEdit, summarize
from ...compilation.numbers import number_key
from ...enums import ActorGender, MetadataField, SiteName
from ..compilation_models import CompilationEdit, CompilationLink, MovieCompilation
from ..models import Actor, Metadata, MetadataActor, MetadataTag, Resource, Tag
from .base import RepositoryMixinBase, acquire_write_lock, chunks

_PAGE = 300


@dataclass(frozen=True, slots=True)
class CompilationFilmRow:
    """判定输入的一行. ``raw`` 是 JSON 原文, 由调用方放线程里解析."""

    id: int
    number: str
    title: str | None
    release: str | None
    runtime: int | None
    studio: str | None
    series: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    tags_locked: bool
    """标签由用户锁着."""
    field_sources: dict[str, str]
    raw: str | None

    def from_old_nfo(self, field: str) -> bool:
        """(fork) 库里这个字段的值取自旧 NFO (含它的译文): 合集判定不用 (清单 A-16)."""
        return self.field_sources.get(field, "").split(":", 1)[0] == SiteName.LOCAL_NFO

    @property
    def judging_title(self) -> str:
        return "" if self.from_old_nfo("title") else self.title or ""

    @property
    def judging_release(self) -> str | None:
        return None if self.from_old_nfo("release") else self.release

    @property
    def judging_runtime(self) -> int | None:
        return None if self.from_old_nfo("runtime") else self.runtime

    @property
    def judging_studio(self) -> str:
        return "" if self.from_old_nfo("studio") else self.studio or ""

    @property
    def judging_actors(self) -> tuple[str, ...]:
        return () if self.from_old_nfo("actors") else self.actors


@dataclass(frozen=True, slots=True)
class CoverRow:
    """一部影片正在用的封面 (本地有记录的)."""

    metadata_id: int
    number: str
    variant: str
    content_type: str
    url: str
    resource: Resource


@dataclass(frozen=True, slots=True)
class CompilationView:
    """一部影片与合集的关系."""

    film: CompilationFilm | None
    sources: tuple[Link, ...] = ()
    """它收录的 (含可能的与去掉的)."""
    containers: tuple[Link, ...] = ()
    """收录了它的 (不含可能的与去掉的)."""


async def detach_compilation(session: AsyncSession, metadata_id: int) -> None:
    """影片删除前去掉它的合集记录; 关系行保留番号, 另一边也不在库里时由下次重算清掉. 不提交事务."""
    await session.exec(delete(MovieCompilation).where(col(MovieCompilation.metadata_id) == metadata_id))
    links = update(CompilationLink)
    await session.exec(links.where(col(CompilationLink.compilation_id) == metadata_id).values(compilation_id=None))
    await session.exec(links.where(col(CompilationLink.source_id) == metadata_id).values(source_id=None))


class CompilationsRepoMixin(RepositoryMixinBase):
    async def compilation_film_pages(
        self, metadata_ids: Sequence[int] | None = None, *, page_size: int = _PAGE, with_raw: bool = True
    ) -> AsyncIterator[list[CompilationFilmRow]]:
        """全部影片 (或 ``metadata_ids``), 一页一个短会话; ``raw`` 按文本取, 不在事件循环线程里反序列化."""
        after = 0
        raw_text = type_coerce(col(Metadata.raw), Text) if with_raw else null()
        wanted = () if metadata_ids is None else (col(Metadata.id).in_(metadata_ids),)
        while True:
            async with self._session() as session:
                statement = (
                    select(Metadata, raw_text)
                    .options(defer(cast("QueryableAttribute[Any]", Metadata.raw)))
                    .where(col(Metadata.id) > after, *wanted)
                    .order_by(col(Metadata.id))
                    .limit(page_size)
                )
                rows = (await session.exec(statement)).all()
            if not rows:
                return
            after = rows[-1][0].id or 0
            yield [
                CompilationFilmRow(
                    id=film.id,
                    number=film.number,
                    title=film.title,
                    release=film.release,
                    runtime=film.runtime,
                    studio=film.studio,
                    series=film.series,
                    actors=tuple(film.actors),
                    tags=tuple(film.tags),
                    tags_locked=MetadataField.TAGS.value in film.user_locked_fields,
                    field_sources=film.field_sources,
                    raw=raw if isinstance(raw, str) else None,
                )
                for film, raw in rows
                if film.id is not None
            ]

    async def cover_rows(self) -> list[CoverRow]:
        """有封面、封面没被用户锁定的影片与封面的资源记录. 一页一个短会话."""
        first = func.json_extract(type_coerce(col(Metadata.thumb_urls), Text), "$[0]")
        needed = (Metadata.number, Metadata.variant, Metadata.content_type, Metadata.user_locked_fields)
        found: list[CoverRow] = []
        after = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(Metadata, Resource)
                        .options(load_only(*(cast("QueryableAttribute[Any]", column) for column in needed)))
                        .join(Resource, col(Resource.url) == first)
                        .where(col(Metadata.id) > after)
                        .order_by(col(Metadata.id))
                        .limit(_PAGE)
                    )
                ).all()
            if not rows:
                return found
            after = rows[-1][0].id or 0
            found += [
                CoverRow(film.id, film.number, film.variant or "", film.content_type, resource.url, resource)
                for film, resource in rows
                if film.id is not None and MetadataField.THUMB_URLS.value not in film.user_locked_fields
            ]

    async def get_compilation_source_cast(self, number: str) -> list[tuple[str, list[str]]]:
        """(fork, Q340) 这部总集编收录的原片番号与出演者 (非男), 给本体没有演员时借用.

        只认写标签那两档可靠程度 (声纹 / 用户确认 / 网站写明), 推断与「可能的」不算; 原片的演员取自旧 NFO 的不算.
        原片的女演员全给出来; 单人的才自动借, 多人的由调用方记待审 (分不出合集收的是谁的片段)."""
        async with self._session() as session:
            links = await session.exec(
                select(col(CompilationLink.source_number), col(CompilationLink.source_id))
                .where(
                    col(CompilationLink.compilation_key) == number_key(number),
                    col(CompilationLink.level).in_([level.value for level in TAG_LEVELS]),
                    col(CompilationLink.candidate).is_(False),
                    col(CompilationLink.removed).is_(False),
                    col(CompilationLink.source_id).is_not(None),
                )
                .order_by(col(CompilationLink.position), col(CompilationLink.source_number))
            )
            out: list[tuple[str, list[str]]] = []
            for source_number, source_id in links.all():
                film = await session.get(Metadata, source_id)
                if film is None or (film.field_sources or {}).get(str(MetadataField.ACTORS)) == str(SiteName.LOCAL_NFO):
                    continue
                stmt = (
                    select(col(Actor.name))
                    .join(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
                    .where(
                        col(MetadataActor.metadata_id) == source_id,
                        or_(col(Actor.gender).is_(None), col(Actor.gender) != ActorGender.MALE),
                    )
                    .order_by(col(Actor.id))
                )
                names = list((await session.exec(stmt)).all())
                if names:
                    out.append((source_number, names))
            return out

    async def compilation_signature(self) -> str:
        """片库影片的增减标识; 变了才值得重算."""
        async with self._session() as session:
            count, last = (await session.exec(select(func.count(), func.max(col(Metadata.id))))).one()
        return f"{count}:{last or 0}"

    async def compilation_edits(self) -> list[UserEdit]:
        async with self._session() as session:
            rows = (await session.exec(select(CompilationEdit).order_by(col(CompilationEdit.created_at)))).all()
        return [UserEdit(row.compilation_key, row.source_key, row.source_number, row.keep) for row in rows]

    async def replace_compilations(self, judgment: Judgment) -> None:
        """整批替换判定结果; 判定期间删掉的影片不写入."""
        stamp = datetime.now(UTC)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            alive = {i for i in (await session.exec(select(col(Metadata.id)))).all() if i is not None}
            await session.exec(delete(CompilationLink))
            await session.exec(delete(MovieCompilation))
            session.add_all(_film_row(film, stamp) for film in judgment.films if film.metadata_id in alive)
            links = [_attached(link, alive) for link in judgment.links]
            session.add_all(_link_row(link) for link in links if _in_library(link))
            await session.commit()

    async def compilation_view(self, metadata_id: int) -> CompilationView:
        async with self._session() as session:
            film = await session.get(MovieCompilation, metadata_id)
            sources = await _links_of(session, metadata_id)
            containers = await session.exec(
                select(CompilationLink)
                .where(*_containing(metadata_id))
                .order_by(col(CompilationLink.compilation_number))
            )
            return CompilationView(
                film=_film_of(film) if film is not None else None,
                sources=tuple(sources),
                containers=tuple(_link_of(row) for row in containers.all()),
            )

    async def compilation_container_count(self, metadata_id: int) -> int:
        """收录了它的合集数, 口径同 ``CompilationView.containers``."""
        async with self._session() as session:
            return (await session.exec(select(func.count()).where(*_containing(metadata_id)))).one()

    async def compilation_source_count(self, metadata_id: int) -> int:
        """这部片收录名单的条数: 不含「可能的」, 含用户去掉的 (要能在页签里恢复)."""
        listed = (
            col(CompilationLink.compilation_id) == metadata_id,
            (col(CompilationLink.level) != LinkLevel.CANDIDATE.value) | col(CompilationLink.removed).is_(True),
        )
        async with self._session() as session:
            return (await session.exec(select(func.count()).select_from(CompilationLink).where(*listed))).one()

    async def movie_compilations(self, metadata_ids: Sequence[int]) -> dict[int, CompilationFilm]:
        out: dict[int, CompilationFilm] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(set(metadata_ids))):
                rows = await session.exec(select(MovieCompilation).where(col(MovieCompilation.metadata_id).in_(chunk)))
                out.update({row.metadata_id: _film_of(row) for row in rows.all()})
        return out

    async def all_movie_compilations(self) -> list[CompilationFilm]:
        async with self._session() as session:
            return [_film_of(row) for row in (await session.exec(select(MovieCompilation))).all()]

    async def compilations_apart(
        self, kinds: Collection[CompilationKind], metadata_ids: Sequence[int] | None = None
    ) -> set[int]:
        """要与单集、系列分开放的影片: ``kinds`` 里的合集. ``metadata_ids`` 为空查全部.

        只有推断、标题也不像的不算. 还没有识别结果的看「合集」标签, 刮削时按标题与片长就能加上.
        """
        if not kinds:
            return set()
        judged = select(MovieCompilation.metadata_id).where(
            col(MovieCompilation.kind).in_([kind.value for kind in kinds]),
            col(MovieCompilation.level).in_([level.value for level in LinkLevel if level in TAG_LEVELS]),
        )
        tagged = (
            select(MetadataTag.metadata_id)
            .join(Tag, col(Tag.id) == col(MetadataTag.tag_id))
            .outerjoin(MovieCompilation, col(MovieCompilation.metadata_id) == col(MetadataTag.metadata_id))
            .where(
                col(Tag.name) == COMPILATION_TAG,
                func.coalesce(col(MovieCompilation.kind), CompilationKind.SELECTION.value)
                == CompilationKind.SELECTION.value,
            )
        )
        wanted = [judged, tagged] if CompilationKind.SELECTION in kinds else [judged]
        found: set[int] = set()
        async with self._session() as session:
            for statement in wanted:
                if metadata_ids is not None:
                    owner = statement.selected_columns[0]
                    statement = statement.where(owner.in_(metadata_ids))
                found.update((await session.exec(statement)).all())
        return found

    async def all_compilation_links(self) -> list[Link]:
        async with self._session() as session:
            return [_link_of(row) for row in (await session.exec(select(CompilationLink))).all()]

    async def compilation_counts(self) -> dict[str, int]:
        async with self._session() as session:
            rows = await session.exec(
                select(col(MovieCompilation.kind), func.count()).group_by(col(MovieCompilation.kind))
            )
            return dict(rows.all())

    async def edit_compilation(self, metadata_id: int, source: str, keep: bool | None) -> bool:
        """记下用户对一条收录关系的决定并立即改结果表; ``keep`` 为空是撤销之前的决定. 影片不在返回 ``False``.

        ``source`` 是番号, 或已有关系的 ``source_key`` (只知道片名的没有番号). 手动加的一条没有别的依据, 去掉它等于撤销.
        """
        source = source.strip()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            film = await session.get(Metadata, metadata_id)
            if film is None:
                return False
            compilation_key = number_key(film.number)
            row = (
                await session.exec(
                    select(CompilationLink).where(
                        CompilationLink.compilation_key == compilation_key,
                        col(CompilationLink.source_key).in_([source, number_key(source)]),
                    )
                )
            ).first()
            link = _link_of(row) if row is not None else None
            if link is None and keep:
                link = await _manual_link(session, film, source)
            if link is None:
                return True
            source_key = link.source_key
            changed = link.confirmed() if keep else link.undecided(removed=keep is False)
            edit = await session.get(CompilationEdit, (compilation_key, source_key))
            for old in (row, edit):
                if old is not None:
                    await session.delete(old)
            await session.flush()
            if changed is not None:
                session.add(_link_row(changed))
                if keep is not None:
                    session.add(
                        CompilationEdit(
                            compilation_key=compilation_key,
                            source_key=source_key,
                            compilation_number=film.number,
                            source_number=changed.source_number,
                            keep=keep,
                        )
                    )
            await session.flush()
            await _refresh_summary(session, film)
            await session.commit()
        return True


async def _manual_link(session: AsyncSession, film: Metadata, source_number: str) -> Link:
    source_key = number_key(source_number)
    if not source_key:
        raise ValueError("番号不能为空")
    if source_key == number_key(film.number):
        raise ValueError("影片不能收录自己")
    rows = (await session.exec(select(col(Metadata.id), col(Metadata.number)))).all()
    source = next(((i, number) for i, number in rows if number_key(number) == source_key), None)
    last = (
        await session.exec(
            select(func.max(col(CompilationLink.position))).where(col(CompilationLink.compilation_id) == film.id)
        )
    ).one()
    return Link(
        compilation_number=film.number,
        compilation_id=film.id,
        compilation_kind=CompilationKind.SELECTION,
        source_number=source[1] if source is not None else source_number,
        source_id=source[0] if source is not None else None,
        position=(last or 0) + 1,
        bases=USER_ONLY,
    )


async def _refresh_summary(session: AsyncSession, film: Metadata) -> None:
    assert film.id is not None
    links = await _links_of(session, film.id)
    row = await session.get(MovieCompilation, film.id)
    if row is not None:
        kind = CompilationKind(row.kind)
    else:
        kind = next((link.compilation_kind for link in links if link.compilation_kind), CompilationKind.SELECTION)
    if row is not None:
        await session.delete(row)
        await session.flush()
    from ...crawlers.series_kinds import is_bonus_disc_pack  # (fork) 顶层导入会成环 (同 ``is_compilation``)

    refused = all(link.removed for link in links)
    # (fork) 附赠总集编碟的两碟装只有用户确认过收录时才算合集 (同 ``judge``)
    bonus = is_bonus_disc_pack(_original_title(film)) and not any(
        LinkBasis.USER in link.bases and not link.removed for link in links
    )
    if not bonus and (not refused or is_compilation(film.title, film.runtime)):
        session.add(_film_row(summarize(film.id, kind, links), datetime.now(UTC)))


def _original_title(film: Metadata) -> str | None:
    """(fork) 标题来源站快照里的原文: 库里的标题可能译过."""
    snapshot = (film.raw or {}).get((film.field_sources or {}).get(str(MetadataField.TITLE), ""))
    title = snapshot.get("title") if isinstance(snapshot, dict) else None
    return title if isinstance(title, str) and title else film.title


async def _links_of(session: AsyncSession, metadata_id: int) -> list[Link]:
    rows = await session.exec(
        select(CompilationLink)
        .where(col(CompilationLink.compilation_id) == metadata_id)
        .order_by(col(CompilationLink.position), col(CompilationLink.source_key))
    )
    return [_link_of(row) for row in rows.all()]


def _containing(metadata_id: int) -> tuple[ColumnElement[bool], ...]:
    return (
        col(CompilationLink.source_id) == metadata_id,
        col(CompilationLink.removed).is_(False),
        col(CompilationLink.level) != LinkLevel.CANDIDATE.value,
    )


def _attached(link: Link, alive: Collection[int | None]) -> Link:
    return replace(
        link,
        compilation_id=link.compilation_id if link.compilation_id in alive else None,
        source_id=link.source_id if link.source_id in alive else None,
    )


def _in_library(link: Link) -> bool:
    return link.compilation_id is not None or link.source_id is not None


def _film_row(film: CompilationFilm, stamp: datetime) -> MovieCompilation:
    return MovieCompilation(
        metadata_id=film.metadata_id,
        kind=film.kind.value,
        total=film.total,
        in_library=film.in_library,
        level=film.level.value if film.level is not None else None,
        presence=film.presence.value if film.presence is not None else None,
        judged_at=stamp,
    )


def _film_of(row: MovieCompilation) -> CompilationFilm:
    return CompilationFilm(
        metadata_id=row.metadata_id,
        kind=CompilationKind(row.kind),
        total=row.total,
        in_library=row.in_library,
        level=LinkLevel(row.level) if row.level is not None else None,
    )


def _link_row(link: Link) -> CompilationLink:
    return CompilationLink(
        compilation_key=link.compilation_key,
        compilation_number=link.compilation_number,
        compilation_id=link.compilation_id,
        compilation_kind=link.compilation_kind.value if link.compilation_kind is not None else None,
        source_key=link.source_key,
        source_number=link.source_number,
        source_id=link.source_id,
        title=link.title,
        position=link.position,
        level=link.level.value,
        candidate=link.candidate,
        bases=sorted(basis.value for basis in link.bases),
        removed=link.removed,
        spans=[list(span) for span in link.spans],
        unheard=link.unheard,
    )


def _link_of(row: CompilationLink) -> Link:
    return Link(
        compilation_number=row.compilation_number,
        compilation_id=row.compilation_id,
        compilation_kind=CompilationKind(row.compilation_kind) if row.compilation_kind is not None else None,
        source_number=row.source_number,
        source_id=row.source_id,
        title=row.title,
        position=row.position,
        bases=frozenset(LinkBasis(basis) for basis in row.bases),
        candidate=row.candidate,
        removed=row.removed,
        spans=tuple((start, end, source) for start, end, source in row.spans),
        unheard=row.unheard,
    )
