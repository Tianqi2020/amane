"""(fork) 规则登记自动重跑 (``handlers/facet_rule_rerun.py``) 用的库内状态: 哪一步还在跑、哪些对象做过 / 失败过, 都从任务与分组里查.

调度不留内存状态: 改设置会重建 worker (连同挂在它上面的钩子)、开发版每次合入都重启, 内存里的「已推迟」「在等谁」都会丢.
这里的查询只数数或只取需要的几列, 不把整组任务 (演员重跑一组近三千条) 读出来.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from sqlalchemy import exists, func, or_, text, update
from sqlmodel import col, select

from ...aggregate.actor_fill_only import REFRESHABLE_FIELDS
from ...aggregate.actor_identity import source_group
from ...aggregate.costar_gate import unasked_cast_sites
from ...aggregate.rescue import SINGLE_SOURCE_ADOPTIONS, CostarReason  # (fork)
from ...crawlers.cast_names import split_role_labels, stored_cast_names
from ...crawlers.parsing import NumberMatch, fc2_article_id, fold_number, number_match
from ...enums import ActorGender, MetadataField, SiteName
from ...parsing import ContentType
from ...utils.film_page_date import FILM_ENTRY_SITES, OTHER_FILM_SITES, other_film
from ...utils.text import has_missing_target_notice
from ..actor_film_index import actor_film_index, film_key
from ..models import (
    Actor,
    ActorAlias,
    ActorIdentityRecord,
    CostarRecord,
    CostarStatus,
    Metadata,
    MetadataActor,
    Resource,
    Task,
    TaskGroup,
    TaskGroupKind,
    TaskStatus,
    TaskType,
    metadata_not_discarded,
)
from .actor_page_claims import not_fill_only
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .costars import is_among, page_listed
from .tasks import _ACTIVE_STATUSES, _insert_tasks, _payload_dict, _PendingTask

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlmodel.ext.asyncio.session import AsyncSession

__all__ = ["RuleRecompute", "RuleRerunsRepoMixin"]

UNCONFIRMED_COSTAR_REASONS = ("single_source", "mirror_unchecked", "reference_only", "page_unverified")
"""(fork) 待审共演里缺第二来源的原因 (``aggregate/rescue.CostarReason``)."""


_DIGITS = re.compile(r"\d+")


def _number_bucket(number: str) -> str:
    """``number_match`` 判为同一部的两种写法必然相同的键 (FC2 的商品号, 否则最后一段数字), 免得两两比对."""
    if (article := fc2_article_id(number)) is not None:
        return f"fc2:{article}"
    runs = _DIGITS.findall(fold_number(number))
    return runs[-1] if runs else ""


def _fills_a_gap(actor: Actor, aliases: Sequence[str], site: str, accepted: Sequence[str]) -> bool:
    raw = actor.raw or {}
    page = raw.get(site)
    if not isinstance(page, Mapping):
        return False
    name = page.get("name")
    if not (name and is_among(str(name), aliases)):
        return False
    day = str(page.get("birthday") or "")
    backed = any(
        source_group(other) != source_group(site) and str((raw.get(other) or {}).get("birthday") or "") == day
        for other in accepted
    )
    if not (day and backed):
        return False
    avbase = raw.get("avbase") or {}
    names = [str(n) for n in (avbase.get("name"), avbase.get("current_name")) if n]
    if names and is_among(str(name), names):  # 能给艺名规则当依据 (avbase 署着页面上的主名)
        return True
    return any(page.get(f) and not getattr(actor, f, None) for f in REFRESHABLE_FIELDS)


class RuleRecompute(NamedTuple):
    """一条替规则登记重跑的离线重算任务."""

    task_id: int
    status: TaskStatus
    rule_ids: frozenset[str]
    run_id: str
    finished_at: datetime | None


class RerunTask(NamedTuple):
    group_id: int
    type: TaskType
    payload: dict[str, Any]
    status: TaskStatus
    finished_at: datetime | None


_TRAILING_TYPES = (TaskType.ACTOR_OVERVIEW_TRANSLATE, TaskType.ACTOR_PUSH, TaskType.OUTPUTS_STALE_CHECK)
"""重算带出来的收尾任务 (补译简介、推送到媒体服务器、只读的 NFO 过期检查): 可能沿用重算的分组, 但不改名字与归属, 后面的步骤不等它们
(补译只有一条线, 可能排几个小时; 过期检查的任务类型被扣住时会一直排着)."""


def _source_in(sources: Collection[str]) -> ColumnElement[bool]:
    return func.json_extract(col(TaskGroup.params), "$.source").in_(sorted(sources))


def _has_profile_snapshot() -> ColumnElement[bool]:
    """演员有 sougouwiki 以外的站点快照 (``handlers/actor_stage_name.py::is_actor_scraped`` 同一口径): 离线重算只处理得了这种."""
    clause = text("EXISTS (SELECT 1 FROM json_each(actors.raw) AS j WHERE j.key != :sougouwiki)")
    return cast("ColumnElement[bool]", clause.bindparams(sougouwiki=str(SiteName.SOUGOUWIKI)))


async def _source_active(session: AsyncSession, sources: Collection[str]) -> bool:
    row = await session.exec(
        select(col(Task.id))
        .join(TaskGroup, col(Task.group_id) == col(TaskGroup.id))
        .where(col(Task.status).in_(_ACTIVE_STATUSES), col(Task.type).not_in(_TRAILING_TYPES), _source_in(sources))
        .limit(1)
    )
    return row.first() is not None


RERUN_ALREADY_QUEUED = 0
"""``create_rerun_group`` 的返回值: 要排的任务全部复用了别处已排着的, 没建新组 (分组 id 从 1 起). 与「上一组没做完」(``None``) 不同: 活已经排上了."""


class RuleRerunsRepoMixin(RepositoryMixinBase):
    async def films_dated_by(self, site: str) -> list[tuple[str, ContentType, str]]:
        """实体发售日取自 ``site`` 快照 (两者相同) 的影片 ``(番号, 类型, 版本)``: 这个站的日期口径改了、旧快照没存原文时补取用.
        弃置、发售日锁定的不算."""
        path = f'$."{site}".release_physical'
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(Metadata)
                    .where(
                        col(Metadata.release_physical).is_not(None),
                        func.json_extract(col(Metadata.raw), path) == col(Metadata.release_physical),
                        col(Metadata.discarded_at).is_(None),
                    )
                    .order_by(col(Metadata.number))
                )
            ).all()
        return [
            (m.number, m.content_type, m.variant or "")
            for m in rows
            if MetadataField.RELEASE not in (m.locked_fields or [])
        ]

    async def iter_shared_casts(self) -> AsyncIterator[Metadata]:
        """名单两人以上、没弃置的影片, 按 id 分批读 (带来源快照, 一次全读太占内存)."""
        last = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(Metadata)
                        .where(
                            col(Metadata.id) > last,
                            func.json_array_length(col(Metadata.actors)) >= 2,
                            col(Metadata.discarded_at).is_(None),
                        )
                        .order_by(col(Metadata.id))
                        .limit(500)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1].id or last
            for meta in rows:
                yield meta

    async def iter_live_raws(self) -> AsyncIterator[tuple[int, list[str], dict]]:
        """没弃置的影片 (id, 标签, raw), 按 id 分批读."""
        last = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(col(Metadata.id), col(Metadata.tags), col(Metadata.raw))
                        .where(col(Metadata.id) > last, col(Metadata.discarded_at).is_(None))
                        .order_by(col(Metadata.id))
                        .limit(500)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1][0] or last
            for metadata_id, tags, raw in rows:
                if metadata_id is not None and raw:
                    yield metadata_id, tags or [], raw

    async def iter_live_covers(self) -> AsyncIterator[tuple[int, str, str, str | None, str | None]]:
        """(fork) 没弃置的影片 (id, 番号, 版本, 首张封面网址, 首张海报网址), 按 id 分批读."""
        last = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(Metadata)
                        .where(col(Metadata.id) > last, col(Metadata.discarded_at).is_(None))
                        .order_by(col(Metadata.id))
                        .limit(500)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1].id or last
            for meta in rows:
                if meta.id is not None:
                    thumb, poster = next(iter(meta.thumb_urls or []), None), next(iter(meta.poster_urls or []), None)
                    yield meta.id, meta.number, meta.variant or "", thumb, poster

    async def urls_with_image(self, urls: Collection[str]) -> set[str]:
        """(fork) 这些网址里有资源记录、且没打占位图标记的."""
        ordered = list(urls)
        found: set[str] = set()
        async with self._session() as session:
            for start in range(0, len(ordered), 500):
                stmt = select(col(Resource.url), col(Resource.meta)).where(
                    col(Resource.url).in_(ordered[start : start + 500])
                )
                found |= {url for url, meta in (await session.exec(stmt)).all() if "placeholder" not in (meta or {})}
        return found

    async def iter_live_texts(self) -> AsyncIterator[tuple[int, str, str, dict]]:
        """(fork) 没弃置的影片 (id, 标题, 简介, raw), 按 id 分批读."""
        last = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(col(Metadata.id), col(Metadata.title), col(Metadata.plot), col(Metadata.raw))
                        .where(col(Metadata.id) > last, col(Metadata.discarded_at).is_(None))
                        .order_by(col(Metadata.id))
                        .limit(500)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1][0] or last
            for metadata_id, title, plot, raw in rows:
                if metadata_id is not None:
                    yield metadata_id, title or "", plot or "", raw or {}

    async def coverless_raws(self) -> list[tuple[int, dict]]:
        """(fork) 封套与海报都空、没弃置的影片 (id, raw)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Metadata.id), col(Metadata.raw))
                    .where(
                        col(Metadata.discarded_at).is_(None),
                        func.json_array_length(func.coalesce(col(Metadata.thumb_urls), "[]")) == 0,
                        func.json_array_length(func.coalesce(col(Metadata.poster_urls), "[]")) == 0,
                    )
                    .order_by(col(Metadata.id))
                )
            ).all()
        return [(metadata_id, raw or {}) for metadata_id, raw in rows if metadata_id is not None]

    async def coverless_jacket_raws(self) -> list[tuple[int, dict]]:
        """(fork, Q46) 封套空着 (海报有没有不论)、没弃置的影片 (id, raw)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Metadata.id), col(Metadata.raw))
                    .where(
                        col(Metadata.discarded_at).is_(None),
                        func.json_array_length(func.coalesce(col(Metadata.thumb_urls), "[]")) == 0,
                    )
                    .order_by(col(Metadata.id))
                )
            ).all()
        return [(metadata_id, raw or {}) for metadata_id, raw in rows if metadata_id is not None]

    async def coverless_stills(self) -> list[tuple[int, dict[str, list[str]]]]:
        """(fork, Q625) 封套空着 (海报有没有不论)、有剧照、没弃置的影片 (id, 剧照分组)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Metadata.id), col(Metadata.extrafanart_urls))
                    .where(
                        col(Metadata.discarded_at).is_(None),
                        func.json_array_length(func.coalesce(col(Metadata.thumb_urls), "[]")) == 0,
                    )
                    .order_by(col(Metadata.id))
                )
            ).all()
        return [(metadata_id, stills) for metadata_id, stills in rows if metadata_id is not None and stills]

    async def metadata_ids_sourced_from(self, site: str, field: str | None = None) -> set[int]:
        """没弃置、``field`` (不给: 任一字段) 的取值来源记为 ``site`` (含带语言后缀的键, 含逗号分隔的多来源里任一项) 的影片 id."""
        clause = text(
            "EXISTS (SELECT 1 FROM json_each(metadata.field_sources) AS s WHERE (:field IS NULL OR s.key = :field)"
            " AND (instr(',' || s.value || ',', ',' || :site || ',') > 0 OR instr(',' || s.value, ',' || :site || ':') > 0))"
        )
        async with self._session() as session:
            rows = await session.exec(
                select(col(Metadata.id)).where(
                    col(Metadata.discarded_at).is_(None), clause.bindparams(site=site, field=field)
                )
            )
            return {i for i in rows.all() if i is not None}

    async def iter_image_urls(self) -> AsyncIterator[tuple[int, list[str]]]:
        """(fork) 没弃置影片的全部图片网址 (封面 / 海报 / 预告片 / 各组剧照): (id, 网址), 按 id 分批读."""
        last = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(  # type: ignore[call-overload]  # ty: ignore[no-matching-overload]
                            col(Metadata.id),
                            col(Metadata.thumb_urls),
                            col(Metadata.poster_urls),
                            col(Metadata.trailer_urls),
                            col(Metadata.extrafanart_urls),
                        )
                        .where(col(Metadata.id) > last, col(Metadata.discarded_at).is_(None))
                        .order_by(col(Metadata.id))
                        .limit(500)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1][0] or last
            for metadata_id, thumbs, posters, trailers, stills in rows:
                if metadata_id is not None:
                    groups = [thumbs or [], posters or [], trailers or [], *(stills or {}).values()]
                    yield metadata_id, [url for group in groups for url in group]

    async def iter_cover_urls(self) -> AsyncIterator[tuple[int, list[str]]]:
        """(fork) 没弃置影片的封面网址 (含备选): (id, 网址), 按 id 分批读."""
        last = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(col(Metadata.id), col(Metadata.thumb_urls))
                        .where(col(Metadata.id) > last, col(Metadata.discarded_at).is_(None))
                        .order_by(col(Metadata.id))
                        .limit(500)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1][0] or last
            for metadata_id, thumbs in rows:
                if metadata_id is not None:
                    yield metadata_id, list(thumbs or [])

    async def cached_resource_urls(self, urls: Collection[str]) -> set[str]:
        """(fork) 这些网址里资源缓存已有文件的."""
        found: set[str] = set()
        for batch in chunks(list(dict.fromkeys(urls))):
            async with self._session() as session:
                stmt = select(Resource.url).where(col(Resource.url).in_(batch), col(Resource.file_path).is_not(None))
                found.update(str(url) for url in (await session.exec(stmt)).all())
        return found

    async def iter_identity_marked_raws(self) -> AsyncIterator[tuple[int, dict]]:
        """来源快照里带 ``_identity`` 标记、没弃置的影片 (id, raw), 按 id 分批读; 只按文本粗筛, 标记的内容由调用方细看."""
        last = 0
        while True:
            async with self._session() as session:
                rows = (
                    await session.exec(
                        select(col(Metadata.id), col(Metadata.raw))
                        .where(
                            col(Metadata.id) > last,
                            func.instr(col(Metadata.raw), '"_identity"') > 0,
                            col(Metadata.discarded_at).is_(None),
                        )
                        .order_by(col(Metadata.id))
                        .limit(500)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1][0] or last
            for metadata_id, raw in rows:
                if metadata_id is not None and raw:
                    yield metadata_id, raw

    async def actors_with_truncated_films(
        self, actor_ids: Sequence[int], sites: Sequence[str], cap: int, *, upto: int | None = None
    ) -> dict[int, list[str]]:
        """``actor_ids`` 里哪些人在 ``sites`` 的资料快照作品表没列全且条数到了 ``cap`` (被旧上限截断; 存的时候「错号（正号）」会拆成两个, 可能多出几条): 演员 id -> 站."""
        out: dict[int, list[str]] = {}
        async with self._session() as session:
            for site in dict.fromkeys(sites):
                for chunk in chunks(list(actor_ids)):
                    stmt = select(col(Actor.id)).where(
                        col(Actor.id).in_(chunk),
                        func.json_extract(col(Actor.raw), f'$."{site}".films_complete') == 0,
                        func.json_array_length(col(Actor.raw), f'$."{site}".film_numbers') >= cap,
                    )
                    if upto is not None:  # (fork) 只要停在旧上限附近的, 不要现行上限截断的长表
                        stmt = stmt.where(func.json_array_length(col(Actor.raw), f'$."{site}".film_numbers') <= upto)
                    for actor_id in (await session.exec(stmt)).all():
                        if actor_id is not None:
                            out.setdefault(actor_id, []).append(site)
        return out

    async def actors_with_unread_film_costars(self, actor_ids: Sequence[int]) -> set[int]:
        """(fork) ``actor_ids`` 里素人百科演员页快照没解析过共演者的 (早先的代码抓的; 读过而页面没写的带 ``film_costars_read``)."""
        out: set[int] = set()
        async with self._session() as session:
            for chunk in chunks(list(actor_ids)):
                stmt = select(col(Actor.id)).where(
                    col(Actor.id).in_(chunk),
                    func.json_type(col(Actor.raw), '$."sougouwiki"') == "object",
                    func.json_extract(col(Actor.raw), '$."sougouwiki".film_costars').is_(None),
                    func.json_extract(col(Actor.raw), '$."sougouwiki".film_costars_read').is_(None),
                )
                out |= {i for i in (await session.exec(stmt)).all() if i is not None}
        return out

    async def films_with_unasked_pending_costars(self) -> list[tuple[str, ContentType, str, list[str]]]:
        """(fork) 有待审共演、还有完整演员表来源没快照的片 ``(番号, 类型, 版本, 缺的站)``; 弃置的不算."""
        async with self._session() as session:
            pending = select(col(CostarRecord.metadata_id)).where(col(CostarRecord.status) == CostarStatus.PENDING)
            stmt = select(Metadata).where(col(Metadata.id).in_(pending), metadata_not_discarded())
            films = list((await session.exec(stmt.order_by(col(Metadata.id)))).all())
        return [
            (m.number, m.content_type, m.variant or "", sites) for m in films if (sites := unasked_cast_sites(m.raw))
        ]

    async def films_with_unconfirmed_costars(self) -> list[tuple[str, ContentType, str, set[str]]]:
        """(fork) 有缺第二来源的待审共演 (``UNCONFIRMED_COSTAR_REASONS``) 的片 ``(番号, 类型, 版本, 已有快照的站)``; 弃置的不算."""
        async with self._session() as session:
            pending = select(col(CostarRecord.metadata_id)).where(
                col(CostarRecord.status) == CostarStatus.PENDING,
                col(CostarRecord.reason).in_(UNCONFIRMED_COSTAR_REASONS),
            )
            stmt = select(Metadata).where(col(Metadata.id).in_(pending), metadata_not_discarded())
            films = list((await session.exec(stmt.order_by(col(Metadata.id)))).all())
        return [
            (m.number, m.content_type, m.variant or "", {key.split(":", 1)[0] for key in (m.raw or {})}) for m in films
        ]

    async def open_costar_film_ids(self) -> set[int]:
        """(fork) 有待审共演、或有人只凭资料页补进名单的片."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.metadata_id)).where(
                or_(
                    col(CostarRecord.status) == CostarStatus.PENDING,
                    page_listed(),
                )
            )
            return set((await session.exec(stmt)).all())

    async def single_source_judged_film_ids(self) -> set[int]:
        """(fork) 单一来源判定 (清单 B-23) 改了会动到的片: 有单一来源待审的共演, 或有人以单一来源加演员库资料 / 作品表证实补进名单的."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.metadata_id)).where(
                or_(
                    (col(CostarRecord.status) == CostarStatus.PENDING)
                    & (col(CostarRecord.reason) == CostarReason.SINGLE_SOURCE),
                    (col(CostarRecord.status) == CostarStatus.ADOPTED)
                    & col(CostarRecord.reason).in_(sorted(SINGLE_SOURCE_ADOPTIONS)),
                )
            )
            return set((await session.exec(stmt)).all())

    async def single_page_added_film_ids(self) -> set[int]:
        """(fork, Q296) 有人只凭一个独立来源的本人资料页补进名单的片."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.metadata_id), col(CostarRecord.sources)).where(page_listed())
            return {
                film_id
                for film_id, sources in (await session.exec(stmt)).all()
                if len({source_group(site) for site in sources}) == 1
            }

    async def actors_with_outdated_own_rows(self, actor_ids: Sequence[int]) -> set[int]:
        """(fork) ``actor_ids`` 里资料页要按现行解析重读的: 待审或凭资料页补进的共演用到其 avwiki_perfect 页、而快照没解析过条目的;
        素人百科页写库里影片的那几条共演者里还有带角色标签整串名字的."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.name), col(CostarRecord.sources)).where(
                or_(
                    col(CostarRecord.status) == CostarStatus.PENDING,
                    page_listed(),
                )
            )
            names = {name for name, sources in (await session.exec(stmt)).all() if "avwiki_perfect" in sources}
        used = set((await cast("Any", self).actor_ids_by_name(names)).values())  # 另一个混入类的方法
        out: set[int] = set()
        wanted = set(actor_ids)
        async with self._session() as session:
            for chunk in chunks(sorted(used & wanted)):
                stmt = select(col(Actor.id)).where(
                    col(Actor.id).in_(chunk),
                    func.json_array_length(col(Actor.raw), '$."avwiki_perfect".film_numbers') > 0,
                    func.json_extract(col(Actor.raw), '$."avwiki_perfect".film_entries').is_(None),
                )
                out |= {i for i in (await session.exec(stmt)).all() if i is not None}
            stmt = select(col(Actor.id), func.json_extract(col(Actor.raw), '$."sougouwiki".film_costars')).where(
                func.json_type(col(Actor.raw), '$."sougouwiki".film_costars') == "object"
            )
            written = (await session.exec(stmt)).all()
            numbers = await session.exec(select(col(Metadata.number)).where(metadata_not_discarded()))
            library = {film_key(number) for number in numbers.all()}
            for actor_id, found in written:
                if actor_id in wanted and any(
                    split_role_labels(name) != name
                    for number, people in json.loads(found).items()
                    if film_key(number) in library
                    for name in people
                ):
                    out.add(actor_id)
        return out

    async def films_with_noted_page_costars(self) -> set[int]:
        """(fork, Q310) 有待审共演是素人百科页带来、而按现行清洗口径名字会变 (带说明文字或连写) 的片."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.metadata_id), col(CostarRecord.name), col(CostarRecord.sources)).where(
                col(CostarRecord.status) == CostarStatus.PENDING
            )
            return {
                metadata_id
                for metadata_id, name, sources in (await session.exec(stmt)).all()
                if SiteName.SOUGOUWIKI.value in sources and stored_cast_names([name]) != [name]
            }

    async def sougouwiki_page_gaps(self) -> dict[int, set[int]]:
        """(fork) 身份核对已采用的素人百科演员页作品表列了库里的片, 而这位非男演员不在那部片的名单里、或只凭资料页补进去的:
        演员 id -> 影片 id (比对同 ``get_film_page_people``, 只差开头数字的也算, 宁可多几部; 番号相同的另一部片不算)."""
        async with self._session() as session:
            stmt = select(col(Metadata.id), col(Metadata.number), col(Metadata.release), col(Metadata.title))
            films = (await session.exec(stmt.where(metadata_not_discarded()))).all()
            entries = await _film_entries(session)
            male = set((await session.exec(select(col(Actor.id)).where(col(Actor.gender) == ActorGender.MALE))).all())
            stmt = select(col(ActorIdentityRecord.actor_id)).where(
                col(ActorIdentityRecord.site) == SiteName.SOUGOUWIKI.value,
                col(ActorIdentityRecord.status) == "accepted",
                not_fill_only(),
            )
            accepted = set((await session.exec(stmt)).all()) - male
            linked = set((await session.exec(select(MetadataActor.metadata_id, MetadataActor.actor_id))).all())
            stmt = select(col(CostarRecord.metadata_id), col(CostarRecord.name)).where(page_listed())
            added: dict[int, list[str]] = {}
            for metadata_id, name in (await session.exec(stmt)).all():
                added.setdefault(metadata_id, []).append(name)
            index = actor_film_index(session)
            out: dict[int, set[int]] = {}
            names: dict[int, list[str]] = {}
            for done, (metadata_id, number, release, title) in enumerate(films):
                if done % 200 == 0:
                    await asyncio.sleep(0)
                if metadata_id is None:
                    continue
                for actor_id, site, written in await index.listings(session, number):
                    if site != SiteName.SOUGOUWIKI.value or actor_id not in accepted:
                        continue
                    if other_film(entries.get((actor_id, site), {}).get(written), release or "", title):
                        continue
                    if (metadata_id, actor_id) in linked:
                        if metadata_id not in added:
                            continue
                        if actor_id not in names:
                            actor = await session.get(Actor, actor_id)
                            aliases = select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id)
                            names[actor_id] = [
                                *([actor.name] if actor else []),
                                *(await session.exec(aliases)).all(),
                            ]
                        if not any(is_among(name, names[actor_id]) for name in added[metadata_id]):
                            continue
                    out.setdefault(actor_id, set()).add(metadata_id)
            return out

    async def costar_mention_inputs(self) -> list[tuple[int, list[set[str]], list[tuple[str, ...]]]]:
        """(fork) 有素人百科页写了共演者的片: ``(影片 id, 各位相关演员的名字与别名, 各页条目写的人)``. 名单里的、资料页列了本片的算相关.

        全库一次读完在内存里比 (启动时挑范围用, 不逐部查库)."""
        async with self._session() as session:
            written: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
            stmt = select(func.json_extract(col(Actor.raw), "$.sougouwiki.film_costars")).where(
                func.json_type(col(Actor.raw), "$.sougouwiki.film_costars") == "object"
            )
            for found in (await session.exec(stmt)).all():
                for number, people in json.loads(found).items():
                    written.setdefault(film_key(number), []).append((number, tuple(people)))
            spellings: dict[int, set[str]] = {}
            for actor_id, name in [
                *(await session.exec(select(col(Actor.id), col(Actor.name)))).all(),
                *(await session.exec(select(col(ActorAlias.actor_id), col(ActorAlias.name)))).all(),
            ]:
                if actor_id is not None:
                    spellings.setdefault(actor_id, set()).add(name)
            # 资料页快照里的主名与别名: 判名单时也认
            paged = text(
                "SELECT actors.id, json_extract(sites.value, '$.name'), json_extract(sites.value, '$.aliases') "
                "FROM actors, json_each(actors.raw) AS sites WHERE sites.type = 'object'"
            )
            for actor_id, name, aliases in (await session.execute(paged)).all():  # type: ignore[deprecated]  # ty: ignore[deprecated]
                found = [name, *(json.loads(aliases) if aliases else ())]
                spellings.setdefault(actor_id, set()).update(n for n in found if isinstance(n, str) and n)
            cast: dict[int, list[int]] = {}
            stmt = select(col(MetadataActor.metadata_id), col(MetadataActor.actor_id))
            for metadata_id, actor_id in (await session.exec(stmt)).all():
                cast.setdefault(metadata_id, []).append(actor_id)
            films = (
                await session.exec(select(col(Metadata.id), col(Metadata.number)).where(metadata_not_discarded()))
            ).all()
            index = actor_film_index(session)
            out: list[tuple[int, list[set[str]], list[tuple[str, ...]]]] = []
            for done, (metadata_id, number) in enumerate(films):
                if done % 200 == 0:
                    await asyncio.sleep(0)
                texts = [
                    people
                    for listed, people in written.get(film_key(number), ())
                    if number_match(listed, number) is not NumberMatch.NONE
                ]
                if metadata_id is None or not texts:
                    continue
                related = {*cast.get(metadata_id, ()), *(row[0] for row in await index.listings(session, number))}
                out.append((metadata_id, [spellings[i] for i in related if i in spellings], texts))
        return out

    async def films_with_other_film_entries(self, actor_id: int | None = None) -> set[int]:
        """(fork) 有演员的资料页作品表 (``OTHER_FILM_SITES``) 里同番号那一条其实是另一部片 (``other_film``) 的片; 给 ``actor_id`` 时只看这位,
        并且只算凭资料页把这位补进名单的片."""
        async with self._session() as session:
            stmt = select(col(Metadata.id), col(Metadata.number), col(Metadata.release), col(Metadata.title))
            films = (await session.exec(stmt.where(metadata_not_discarded()))).all()
            entries = await _film_entries(session, actor_id)
            if not entries:
                return set()
            if actor_id is not None:
                wanted = {number for found in entries.values() for number in found}
                buckets = {_number_bucket(number) for number in wanted}
                added = await _page_added(session)
                actor = await session.get(Actor, actor_id)
                aliases = await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))
                names = [*([actor.name] if actor else []), *aliases.all()]
                films = [
                    f
                    for f in films
                    if f[0] in added
                    and _number_bucket(f[1]) in buckets
                    and any(is_among(name, names) for name in added[f[0]])
                ]
            index = actor_film_index(session)
            out: set[int] = set()
            for done, (metadata_id, number, release, title) in enumerate(films):
                if done % 200 == 0:
                    await asyncio.sleep(0)
                if metadata_id is None or not release:
                    continue
                for found_id, site, written in await index.listings(session, number):
                    if other_film(entries.get((found_id, site), {}).get(written), release, title):
                        out.add(metadata_id)
            return out

    async def actors_with_undated_film_pages(
        self, actor_ids: Sequence[int] | None = None, sites: Sequence[str] = FILM_ENTRY_SITES
    ) -> dict[int, list[str]]:
        """(fork) 凭资料页补进过 (或认不出是不是本片、没补) 某部片、而 ``sites`` 里某站的演员页快照没解析过条目日期与片名的演员 -> 缺的站;
        ``actor_ids`` 非空时只看其中的."""
        async with self._session() as session:
            names = {name for found in (await _page_added(session, undated=True)).values() for name in found}
        used = set((await cast("Any", self).actor_ids_by_name(names)).values())  # 另一个混入类的方法
        if actor_ids is not None:
            used &= set(actor_ids)
        out: dict[int, list[str]] = {}
        async with self._session() as session:
            for site in sites:
                for chunk in chunks(sorted(used)):
                    stmt = select(col(Actor.id)).where(
                        col(Actor.id).in_(chunk),
                        func.json_array_length(col(Actor.raw), f'$."{site}".film_numbers') > 0,
                        func.json_extract(col(Actor.raw), f'$."{site}".film_entries').is_(None),
                    )
                    for actor_id in (await session.exec(stmt)).all():
                        if actor_id is not None:
                            out.setdefault(actor_id, []).append(site)
        return out

    async def actors_with_numbers_only_additions(self, actor_ids: Sequence[int], sites: Sequence[str]) -> set[int]:
        """(fork) 凭 ``sites`` 的资料页补进过 (或只给番号被拦下) 某部片、而那一站快照没解析过条目日期与片名的演员."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.name), col(CostarRecord.sources)).where(_page_based(undated=True))
            rows = (await session.exec(stmt)).all()
        ids = await cast("Any", self).actor_ids_by_name({name for name, _ in rows})  # 另一个混入类的方法
        wanted = set(actor_ids)
        out: set[int] = set()
        async with self._session() as session:
            for name, sources in rows:
                if (actor_id := ids.get(name)) not in wanted:
                    continue
                for site in set(sites) & set(sources or ()):
                    stmt = select(col(Actor.id)).where(
                        col(Actor.id) == actor_id,
                        func.json_type(col(Actor.raw), f'$."{site}"') == "object",
                        func.json_extract(col(Actor.raw), f'$."{site}".film_entries').is_(None),
                    )
                    if (await session.exec(stmt)).first() is not None:
                        out.add(actor_id)
        return out

    async def films_added_by_pages(self) -> set[int]:
        """(fork) 有人凭资料页补进名单 (或认不出页面条目是不是本片、没补) 的片."""
        async with self._session() as session:
            stmt = select(col(CostarRecord.metadata_id)).where(_page_based(undated=True))
            return set((await session.exec(stmt)).all())

    async def actors_with_unread_film_pages(self, number: str) -> dict[int, list[str]]:
        """(fork) 作品表列了 ``number``、身份已采用、但快照还没按现行解析重读过的资料页 (avwiki_perfect): 演员 id -> 站."""
        site = SiteName.AVWIKI_PERFECT.value
        async with self._session() as session:
            ids = {a for a, s, _ in await actor_film_index(session).listings(session, number) if s == site}
            if not ids:
                return {}
            stmt = (
                select(col(Actor.id))
                .join(ActorIdentityRecord, col(ActorIdentityRecord.actor_id) == col(Actor.id))
                .where(
                    col(Actor.id).in_(ids),
                    col(ActorIdentityRecord.site) == site,
                    col(ActorIdentityRecord.status) == "accepted",
                    func.json_extract(col(Actor.raw), f'$."{site}".film_costars_read').is_(None),
                )
            )
            return {i: [site] for i in (await session.exec(stmt)).all() if i is not None}

    async def actors_with_overview_notices(self, actor_ids: Sequence[int]) -> set[int]:
        """(fork) 维基快照的简介里带消歧义模板报错的 (取用时由 ``normalize_long_text`` 清掉, 重算一次换上)."""
        out: set[int] = set()
        overview = func.json_extract(col(Actor.raw), "$.wikipedia.overview")
        async with self._session() as session:
            for chunk in chunks(list(actor_ids)):
                stmt = select(col(Actor.id), overview).where(col(Actor.id).in_(chunk), overview.contains("面不存在"))
                out.update(i for i, text in (await session.exec(stmt)).all() if i and has_missing_target_notice(text))
        return out

    async def actors_with_fillable_alias_pages(self, actor_ids: Sequence[int]) -> set[int]:
        """(fork) ``actor_ids`` 里有这种没采用的页面的: 主名是她的别名, 生日与别的独立来源组作品核对通过的页面同一天,
        并且给得出她现在空着的字段、或主名是 avbase 署的名字 (``resolve_site_results`` 会把它认回来只填空)."""
        out: set[int] = set()
        async with self._session() as session:
            for chunk in chunks(list(actor_ids)):
                stmt = select(ActorIdentityRecord).where(col(ActorIdentityRecord.actor_id).in_(chunk))
                records: dict[int, list[ActorIdentityRecord]] = {}
                for row in (await session.exec(stmt)).all():
                    records.setdefault(row.actor_id, []).append(row)
                for actor_id, rows in records.items():
                    unused = [
                        r.site for r in rows if r.status in ("unused", "held")
                    ]  # 不按理由文字挑: 各种措辞都要进来
                    if not unused or (actor := await session.get(Actor, actor_id)) is None:
                        continue
                    stmt = select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id)
                    aliases = (await session.exec(stmt)).all()
                    accepted = [r.site for r in rows if r.status == "accepted" and r.evidence == "confirmed"]
                    if any(_fills_a_gap(actor, aliases, site, accepted) for site in unused):
                        out.add(actor_id)
        return out

    async def costar_affected_ids(self) -> list[int]:
        """(fork) 「只算受影响的片」(``RuleChange.affected_only``) 的范围, 未弃置的影片 id, 升序. 四类取并集: 有素人百科片条目快照的;
        有共演记录的; 番号写在某位演员的素人百科页共演线索 (``film_costars``) 里的 (比对同 ``costars.py``: ``number_match``);
        身份核对已采用的资料页列了它、而那位非男演员不在它现在名单里的 (重算时会补人, 见 ``get_film_page_people``).
        后两类要等演员重算做完才准."""
        async with self._session() as session:
            live = metadata_not_discarded()
            stmt = select(col(Metadata.id)).where(
                live, func.json_type(col(Metadata.raw), '$."sougouwiki_film"').is_not(None)
            )
            ids = {i for i in (await session.exec(stmt)).all() if i is not None}
            stmt = (
                select(col(Metadata.id))
                .join(CostarRecord, col(CostarRecord.metadata_id) == col(Metadata.id))
                .where(live)
                .distinct()
            )
            ids |= {i for i in (await session.exec(stmt)).all() if i is not None}
            written: dict[str, set[str]] = {}
            stmt = select(func.json_extract(col(Actor.raw), "$.sougouwiki.film_costars")).where(
                func.json_type(col(Actor.raw), "$.sougouwiki.film_costars") == "object"
            )
            for found in (await session.exec(stmt)).all():
                for number in json.loads(found):
                    written.setdefault(_number_bucket(number), set()).add(number)
            films = (await session.exec(select(col(Metadata.id), col(Metadata.number)).where(live))).all()
            male = set((await session.exec(select(col(Actor.id)).where(col(Actor.gender) == ActorGender.MALE))).all())
            stmt = select(col(ActorIdentityRecord.actor_id), col(ActorIdentityRecord.site)).where(
                col(ActorIdentityRecord.status) == "accepted", not_fill_only()
            )
            accepted = {(actor_id, site) for actor_id, site in (await session.exec(stmt)).all() if actor_id not in male}
            linked = set((await session.exec(select(MetadataActor.metadata_id, MetadataActor.actor_id))).all())
            index = actor_film_index(session)
            for done, (metadata_id, number) in enumerate(films):
                if done % 200 == 0:
                    await asyncio.sleep(0)  # 近万部逐部比对, 中间让出事件循环
                if metadata_id is None or metadata_id in ids:
                    continue
                mentioned = written.get(_number_bucket(number), set()) | {
                    listed
                    for actor_id, site, listed in await index.listings(session, number)
                    if (actor_id, site) in accepted and (metadata_id, actor_id) not in linked
                }
                if any(number_match(name, number) is not NumberMatch.NONE for name in mentioned):
                    ids.add(metadata_id)
        return sorted(ids)

    async def has_live_metadata(self) -> bool:
        """库里有没有未弃置的影片."""
        async with self._session() as session:
            return (
                await session.exec(select(col(Metadata.id)).where(metadata_not_discarded()).limit(1))
            ).first() is not None

    async def recompute_busy(self) -> bool:
        """有离线重算在排队 / 运行, 或某次重算采用出来的刮削还没做完 (它们沿用重算的分组; 收尾任务不算)."""
        async with self._session() as session:
            row = await session.exec(
                select(col(Task.id))
                .join(TaskGroup, col(Task.group_id) == col(TaskGroup.id), isouter=True)
                .where(
                    col(Task.status).in_(_ACTIVE_STATUSES),
                    col(Task.type).not_in(_TRAILING_TYPES),
                    or_(col(Task.type) == TaskType.RECOMPUTE, col(TaskGroup.kind) == TaskGroupKind.RECOMPUTE),
                )
                .limit(1)
            )
            return row.first() is not None

    async def rerun_active(self, sources: Collection[str]) -> bool:
        """``params.source`` 在 ``sources`` 里的分组还有没做完的任务 (收尾任务不算)."""
        async with self._session() as session:
            return await _source_active(session, sources)

    async def rule_recomputes(self) -> list[RuleRecompute]:
        """替规则登记重跑的离线重算任务 (载荷带 ``rule_change_ids``), 新的在前. 按任务而不按分组找: 用户在任务页点「重试」克隆出来的在别的分组里."""
        async with self._session() as session:
            rows = await session.exec(
                select(Task)
                .where(
                    col(Task.type) == TaskType.RECOMPUTE,
                    func.json_array_length(col(Task.payload), "$.rule_change_ids") > 0,
                )
                .order_by(col(Task.id).desc())
            )
            return [
                RuleRecompute(
                    t.id,
                    t.status,
                    frozenset(map(str, t.payload["rule_change_ids"])),
                    str((t.result or {}).get("run_id") or ""),
                    t.finished_at,
                )
                for t in rows.all()
                if t.id is not None
            ]

    async def rerun_groups(self, source: str, rule_ids: Collection[str]) -> list[tuple[int, dict[str, Any]]]:
        """``source`` 的分组里, 替 ``rule_ids`` 每一条都重跑的 (id, 参数), 新的在前. 只覆盖其中几条的不算: 剩下的规则没落到那次处理的对象上."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(TaskGroup.id), col(TaskGroup.params))
                .where(col(TaskGroup.kind) == TaskGroupKind.SYSTEM, _source_in([source]))
                .order_by(col(TaskGroup.id).desc())
            )
            wanted = set(rule_ids)
            return [
                (group_id, dict(params))
                for group_id, params in rows.all()
                if group_id is not None and wanted <= set(map(str, (params or {}).get("rule_change_ids") or []))
            ]

    async def rerun_groups_without_flag(self, kind: TaskGroupKind, sources: Collection[str], flag: str) -> list[int]:
        """``params.source`` 在 ``sources`` 里、有任务做成过、参数里还没有 ``flag`` 标记的分组, 升序."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(TaskGroup.id))
                .where(
                    col(TaskGroup.kind) == kind,
                    _source_in(sources),
                    func.json_extract(col(TaskGroup.params), f"$.{flag}").is_(None),
                    exists().where(col(Task.group_id) == col(TaskGroup.id), col(Task.status) == TaskStatus.DONE),
                )
                .order_by(col(TaskGroup.id))
            )
            return [i for i in rows.all() if i is not None]

    async def rerun_tasks(self, source: str) -> list[RerunTask]:
        """``source`` 的分组里的任务 (分类重跑一组只有几条), 按 id 升序."""
        async with self._session() as session:
            rows = await session.exec(
                select(Task)
                .join(TaskGroup, col(Task.group_id) == col(TaskGroup.id))
                .where(col(TaskGroup.kind) == TaskGroupKind.SYSTEM, _source_in([source]))
                .order_by(col(Task.id))
            )
            return [
                RerunTask(t.group_id, t.type, dict(t.payload or {}), t.status, t.finished_at)
                for t in rows.all()
                if t.group_id is not None
            ]

    async def group_finished_since(self, group_id: int, since: datetime) -> bool:
        """这一组有没有任务在 ``since`` 之后才做完 / 失败 (收尾任务不算)."""
        async with self._session() as session:
            row = await session.exec(
                select(col(Task.id))
                .where(
                    col(Task.group_id) == group_id,
                    col(Task.type).not_in(_TRAILING_TYPES),
                    col(Task.finished_at) > since,
                )
                .limit(1)
            )
            return row.first() is not None

    async def actor_rerun_outcomes(self, group_ids: Sequence[int]) -> dict[int, TaskStatus]:
        """这几组演员任务里每位演员最近一次的状态."""
        out: dict[int, TaskStatus] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(group_ids)):
                rows = await session.exec(
                    select(func.json_extract(col(Task.payload), "$.actor_id"), col(Task.status))
                    .where(col(Task.group_id).in_(chunk), col(Task.type) == TaskType.ACTOR_SCRAPE)
                    .order_by(col(Task.id))
                )
                out.update({int(actor_id): status for actor_id, status in rows.all() if actor_id is not None})
        return out

    async def stale_actor_ids(self, before: datetime) -> list[int]:
        """上次处理早于 ``before`` (或没处理过) 的演员 id, 升序."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(Actor.id))
                .where(or_(col(Actor.last_scraped_at).is_(None), col(Actor.last_scraped_at) < before))
                .order_by(col(Actor.id))
            )
            return [i for i in rows.all() if i is not None]

    async def replace_actor_snapshot(
        self, actor_id: int, site: str, old: Mapping[str, Any], new: Mapping[str, Any]
    ) -> bool:
        """(fork) 重新解析出的站点快照换进 ``Actor.raw``; 库里这份已经不是 ``old`` (刚重抓过) 时不动, 返回 ``False``."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None or (actor.raw or {}).get(site) != old:
                return False
            actor.raw = {**(actor.raw or {}), site: dict(new)}
            session.add(actor)
            await session.commit()
            return True

    async def actors_with_snapshots(self, actor_ids: Sequence[int], *, limit: int | None = None) -> list[int]:
        """``actor_ids`` 里有资料站快照、离线重算处理得了的; ``limit``: 找到这么多位就停 (快照列很大, 只问「有没有」时不逐人读)."""
        out: list[int] = []
        async with self._session() as session:
            for chunk in chunks(list(actor_ids)):
                stmt = select(col(Actor.id)).where(col(Actor.id).in_(chunk), _has_profile_snapshot())
                if limit is not None:
                    stmt = stmt.limit(limit - len(out))
                out.extend(i for i in (await session.exec(stmt)).all() if i is not None)
                if limit is not None and len(out) >= limit:
                    break
        return sorted(out)

    async def active_actor_ids(self) -> set[int]:
        """有演员刮削在排队 / 运行的演员 id; (fork) 只补抓点名站的不算, 离线重算不并进它 (``_insert_tasks``)."""
        async with self._session() as session:
            rows = await session.exec(
                select(func.json_extract(col(Task.payload), "$.actor_id")).where(
                    col(Task.type) == TaskType.ACTOR_SCRAPE,
                    col(Task.status).in_(_ACTIVE_STATUSES),
                    func.coalesce(func.json_array_length(col(Task.payload), "$.only_sites"), 0) == 0,
                )
            )
            return {int(i) for i in rows.all() if i is not None}

    async def actor_ids_fetching(self, sites: Collection[str]) -> set[int]:
        """(fork) 有会请求 ``sites`` 里任一站的演员刮削在排队 / 运行的演员 id: 不限站的联网刮削, 或点名 / 补抓列表与之相交的."""
        wanted = set(sites)
        async with self._session() as session:
            rows = await session.exec(
                select(col(Task.payload)).where(
                    col(Task.type) == TaskType.ACTOR_SCRAPE, col(Task.status).in_(_ACTIVE_STATUSES)
                )
            )
            found: set[int] = set()
            for payload in rows.all():
                only = payload.get("only_sites") or []
                named = wanted & {*only, *(payload.get("refetch_sites") or [])}
                if named or not (only or payload.get("offline")):
                    found.add(int(payload["actor_id"]))
            return found

    async def actor_rechecks_active(self) -> bool:
        """有连带重核 (``ActorScrapePayload.recheck``, 不论在哪个分组) 在排队 / 运行."""
        async with self._session() as session:
            row = await session.exec(
                select(col(Task.id))
                .where(
                    col(Task.type) == TaskType.ACTOR_SCRAPE,
                    col(Task.status).in_(_ACTIVE_STATUSES),
                    func.json_extract(col(Task.payload), "$.recheck") > 0,
                )
                .limit(1)
            )
            return row.first() is not None

    async def recomputable_actor_ids(self) -> set[int]:
        """有资料站快照、离线重算处理得了的演员 id (规则登记的「还没重跑」只数他们)."""
        async with self._session() as session:
            return {
                i
                for i in (await session.exec(select(col(Actor.id)).where(_has_profile_snapshot()))).all()
                if i is not None
            }

    async def create_rerun_group(
        self,
        source: str,
        rule_ids: Sequence[str],
        tasks: Sequence[tuple[TaskType, dict[str, object]]],
        *,
        priority: int = 0,
    ) -> int | None:
        """建一个重跑分组并排上它的全部任务; 同一 ``source`` 还有没做完的返回 ``None``; 任务全部复用了别处已排的返回 ``RERUN_ALREADY_QUEUED``. 两种都什么都不建.

        判断、建组、入队在同一个写事务里: 新旧两个 worker 的钩子同时到只建出一组; 建到一半崩溃不会留下缺任务的组 (缺的会被当成做完了)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if await _source_active(session, [source]):
                return None
            group = TaskGroup(
                kind=TaskGroupKind.SYSTEM, title="", params={"source": source, "rule_change_ids": list(rule_ids)}
            )
            session.add(group)
            await session.flush()
            assert group.id is not None
            group_id = group.id
            created = await _insert_tasks(
                session, [_PendingTask(t, _payload_dict(p), priority, None, group_id) for t, p in tasks]
            )
            if all(task.group_id != group_id for task in created):
                await session.rollback()  # 全部复用了别处已排的: 不留空组
                return RERUN_ALREADY_QUEUED
            await session.commit()
        self._notify_groups([group_id])
        return group_id

    async def update_group_params(self, group_id: int, values: Mapping[str, object]) -> bool:
        """往分组参数里并入 ``values``; 分组不存在返回假."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            group = await session.get(TaskGroup, group_id)
            if group is None:
                return False
            await session.exec(
                update(TaskGroup).where(col(TaskGroup.id) == group_id).values(params={**(group.params or {}), **values})
            )
            await session.commit()
            return True


async def _film_entries(session: AsyncSession, actor_id: int | None = None) -> dict[tuple[int, str], dict[str, str]]:
    """(fork) 身份核对已采用、能认出另一部片的资料页 (``OTHER_FILM_SITES``) 的 ``film_entries``: (演员 id, 站) -> 番号 -> 「日期 片名开头」."""
    out: dict[tuple[int, str], dict[str, str]] = {}
    for site in OTHER_FILM_SITES:
        stmt = (
            select(col(Actor.id), func.json_extract(col(Actor.raw), f'$."{site}".film_entries'))
            .join(ActorIdentityRecord, col(ActorIdentityRecord.actor_id) == col(Actor.id))
            .where(
                col(ActorIdentityRecord.site) == site,
                col(ActorIdentityRecord.status) == "accepted",
                func.json_type(col(Actor.raw), f'$."{site}".film_entries') == "object",
            )
        )
        if actor_id is not None:
            stmt = stmt.where(col(Actor.id) == actor_id)
        for found_id, found in (await session.exec(stmt)).all():
            if found_id is not None:
                out[found_id, site] = json.loads(found)
    return out


def _page_based(*, undated: bool) -> ColumnElement[bool]:
    """(fork) 只凭演员资料页补进名单的记录; ``undated`` 时连认不出页面条目是不是本片、没补的 (``page_unmatched``) 一起."""
    added = page_listed()
    return or_(added, col(CostarRecord.reason) == CostarReason.PAGE_UNMATCHED) if undated else added


async def _page_added(session: AsyncSession, *, undated: bool = False) -> dict[int, list[str]]:
    """(fork) 影片 id -> 只凭演员资料页补进名单的名字; ``undated`` 时连认不出页面条目是不是本片、没补的 (``page_unmatched``) 一起."""
    stmt = select(col(CostarRecord.metadata_id), col(CostarRecord.name)).where(_page_based(undated=undated))
    out: dict[int, list[str]] = {}
    for metadata_id, name in (await session.exec(stmt)).all():
        out.setdefault(metadata_id, []).append(name)
    return out
