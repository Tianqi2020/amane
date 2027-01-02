"""(fork) 与 115 传输的事 (``cloud115_jobs``) 的数据访问. 业务见 ``amane.cloud115.jobs``."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypedDict, Unpack

from sqlalchemy import and_, case, func, or_
from sqlalchemy import select as sa_select
from sqlmodel import col, select

from ..cloud115_models import (
    Cloud115File,
    Cloud115Job,
    Cloud115JobKind,
    Cloud115JobProblem,
    Cloud115JobState,
    Cloud115JobStatus,
    Cloud115Mark,
    Cloud115Original,
)
from ..cloud115_sort import Cloud115JobSortField, job_order
from ..discard import DiscardRecord
from ..models import DiscardPack, Metadata, SortOrder
from ..sql_casefold import folded  # (fork)
from .base import RepositoryMixinBase, acquire_write_lock, chunks

if TYPE_CHECKING:
    from collections.abc import Collection

    from sqlalchemy import ColumnElement

    from ..discard import DiscardedArchive

_LIVE = (
    Cloud115JobStatus.PENDING,
    Cloud115JobStatus.WORKING,
    Cloud115JobStatus.WAITING,
    Cloud115JobStatus.PROBLEM,
)
ON_THIS_MACHINE = ("active", "restore_pending")
"""正式登记的包 (``DiscardPack.state``)."""


@dataclass(frozen=True, slots=True)
class PackKey:
    key_id: str | None
    password_id: str | None


@dataclass(frozen=True, slots=True)
class UnsentFilm:
    metadata_id: int
    number: str
    variant: str
    discarded_at: datetime
    size: int
    """没传的包共多大."""


def _registered() -> tuple[ColumnElement[bool], ...]:
    """弃置时打的三种包里正式登记、没有退役的."""
    return (
        col(DiscardPack.kind).in_(("video", "data", "internal")),
        col(DiscardPack.state).in_(ON_THIS_MACHINE),
        col(DiscardPack.retired_at).is_(None),
    )


class JobChanges(TypedDict, total=False):
    status: Cloud115JobStatus
    plan: dict[str, object]
    problem: Cloud115JobProblem | None
    detail: str | None
    size: int
    wait_until: datetime | None
    finished_at: datetime | None


class Cloud115JobsRepoMixin(RepositoryMixinBase):
    async def cloud115_add_job(self, job: Cloud115Job) -> Cloud115Job:
        """排上一件事. 同一部片同一种的还没做完时不重复排: 返回那一件, 停着的 (等待、有问题) 改成马上再做."""
        async with self._write_session() as session:
            stmt = select(Cloud115Job).where(
                col(Cloud115Job.kind) == job.kind,
                col(Cloud115Job.match_key) == job.match_key,
                col(Cloud115Job.variant) == job.variant,
                col(Cloud115Job.status).in_(_LIVE),
            )
            row = (await session.exec(stmt)).first()
            if row is None:
                row = job
            elif row.status in (Cloud115JobStatus.WAITING, Cloud115JobStatus.PROBLEM):
                row.sqlmodel_update({"status": Cloud115JobStatus.PENDING, "problem": None, "detail": None})
                row.plan, row.wait_until, row.updated_at = job.plan, None, datetime.now(UTC)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def cloud115_job(self, job_id: int) -> Cloud115Job | None:
        async with self._session() as session:
            return await session.get(Cloud115Job, job_id)

    async def cloud115_next_job(
        self, now: datetime, *, order: Collection[Cloud115JobKind], skip: Collection[int]
    ) -> Cloud115Job | None:
        """接下来做哪一件: ``order`` 靠前的种类先做, 同一种里做了一半的先做, 再按先来后到."""
        rank = case({kind: index for index, kind in enumerate(order)}, value=col(Cloud115Job.kind), else_=len(order))
        async with self._session() as session:
            stmt = (
                select(Cloud115Job)
                .where(
                    or_(
                        col(Cloud115Job.status).in_((Cloud115JobStatus.PENDING, Cloud115JobStatus.WORKING)),
                        (col(Cloud115Job.status) == Cloud115JobStatus.WAITING) & (col(Cloud115Job.wait_until) <= now),
                    ),
                    col(Cloud115Job.kind).in_(list(order)),
                    col(Cloud115Job.id).not_in(list(skip)),
                )
                .order_by(
                    rank,
                    case((col(Cloud115Job.status) == Cloud115JobStatus.WORKING, 0), else_=1),
                    col(Cloud115Job.id),
                )
                .limit(1)
            )
            return (await session.exec(stmt)).first()

    async def cloud115_change_job(self, job_id: int, **changes: Unpack[JobChanges]) -> Cloud115Job:
        async with self._write_session() as session:
            row = await session.get(Cloud115Job, job_id)
            if row is None:
                raise LookupError(f"没有这件传输 {job_id}")
            row.sqlmodel_update({**changes, "updated_at": datetime.now(UTC)})
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def cloud115_query_jobs(
        self,
        statuses: Collection[Cloud115JobStatus],
        *,
        metadata_id: int | None = None,
        offset: int,
        limit: int,
        sort: Cloud115JobSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[Cloud115Job], int]:
        """默认正在做的在前, 其余新的在前. ``metadata_id``: 只要这部片的."""
        chosen = col(Cloud115Job.status).in_(list(statuses))
        if metadata_id is not None:
            chosen = and_(chosen, col(Cloud115Job.metadata_id) == metadata_id)
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(Cloud115Job).where(chosen))).one()
            stmt = select(Cloud115Job).where(chosen).order_by(*job_order(sort, order)).offset(offset).limit(limit)
            return list((await session.exec(stmt)).all()), int(total)

    async def cloud115_job_counts(self) -> dict[Cloud115JobStatus, int]:
        async with self._session() as session:
            stmt = sa_select(col(Cloud115Job.status), func.count()).group_by(col(Cloud115Job.status))
            rows = (await (await session.connection()).execute(stmt)).all()
        return {Cloud115JobStatus(status): int(count) for status, count in rows}

    async def cloud115_jobs_of(self, kind: Cloud115JobKind) -> list[Cloud115Job]:
        """这一种做完的, 先做完的在前."""
        async with self._session() as session:
            stmt = select(Cloud115Job).where(
                col(Cloud115Job.kind) == kind, col(Cloud115Job.status) == Cloud115JobStatus.DONE
            )
            return list((await session.exec(stmt.order_by(col(Cloud115Job.id)))).all())

    async def cloud115_unfinished_cancels(self) -> list[Cloud115Job]:
        """用户取消了、115 上的云下载任务还没取消的."""
        async with self._session() as session:
            stmt = select(Cloud115Job).where(
                col(Cloud115Job.kind) == Cloud115JobKind.CLOUD,
                col(Cloud115Job.status) == Cloud115JobStatus.CANCELED,
                col(Cloud115Job.problem) == Cloud115JobProblem.CLOUD_RUNNING,
            )
            return list((await session.exec(stmt.order_by(col(Cloud115Job.id)))).all())

    async def cloud115_last_jobs(
        self, match_keys: Collection[str], kinds: Collection[Cloud115JobKind]
    ) -> dict[str, Cloud115Job]:
        """这些番号最近一件没取消的, 只看 ``kinds``."""
        found: dict[str, Cloud115Job] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(match_keys)):
                stmt = select(Cloud115Job).where(
                    col(Cloud115Job.match_key).in_(chunk),
                    col(Cloud115Job.kind).in_(list(kinds)),
                    col(Cloud115Job.status) != Cloud115JobStatus.CANCELED,
                )
                rows = (await session.exec(stmt.order_by(col(Cloud115Job.id)))).all()
                found |= {row.match_key: row for row in rows}
        return found

    async def cloud115_live_jobs(self, match_keys: Collection[str]) -> dict[str, list[Cloud115Job]]:
        """这些番号没做完的 (等着的、有问题的也算), 按比对键归组."""
        found: dict[str, list[Cloud115Job]] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(match_keys)):
                stmt = select(Cloud115Job).where(
                    col(Cloud115Job.match_key).in_(chunk), col(Cloud115Job.status).in_(_LIVE)
                )
                for row in (await session.exec(stmt.order_by(col(Cloud115Job.id)))).all():
                    found.setdefault(row.match_key, []).append(row)
        return found

    async def cloud115_done_jobs(self, match_key: str, kind: Cloud115JobKind) -> list[Cloud115Job]:
        """这个番号做完的, 新的在前."""
        async with self._session() as session:
            stmt = (
                select(Cloud115Job)
                .where(
                    col(Cloud115Job.match_key) == match_key,
                    col(Cloud115Job.kind) == kind,
                    col(Cloud115Job.status) == Cloud115JobStatus.DONE,
                )
                .order_by(col(Cloud115Job.id).desc())
            )
            return list((await session.exec(stmt)).all())

    async def cloud115_jobs_asked(self, kind: Cloud115JobKind) -> dict[tuple[str, str], datetime]:
        """(番号比对键, 同号区分值) → 最近一次排这种事的时间."""
        async with self._session() as session:
            stmt = (
                sa_select(col(Cloud115Job.match_key), col(Cloud115Job.variant), func.max(col(Cloud115Job.created_at)))
                .where(col(Cloud115Job.kind) == kind)
                .group_by(col(Cloud115Job.match_key), col(Cloud115Job.variant))
            )
            rows = (await (await session.connection()).execute(stmt)).all()
        return {(key, variant): at for key, variant, at in rows}

    async def cloud115_job_state(self) -> Cloud115JobState:
        async with self._session() as session:
            return await session.get(Cloud115JobState, 1) or Cloud115JobState()

    async def cloud115_set_job_state(
        self, *, paused: bool, stopped: str | None = None, error: str | None = None
    ) -> None:
        async with self._write_session() as session:
            row = await session.get(Cloud115JobState, 1) or Cloud115JobState()
            row.paused, row.stopped, row.error, row.updated_at = paused, stopped, error, datetime.now(UTC)
            session.add(row)
            await session.commit()

    # --- 文件索引 ---

    async def cloud115_index_file(self, entry: Cloud115File, *, version: str | None) -> None:
        """刚传上去归了位的文件写进索引; ``version``: 它的来源, 不知道为空."""
        async with self._write_session() as session:
            await session.merge(entry)
            if version is not None or entry.manual_number is not None:
                mark = await session.get(Cloud115Mark, entry.id) or Cloud115Mark(file_id=entry.id)
                mark.version, mark.manual_number, mark.updated_at = version, entry.manual_number, datetime.now(UTC)
                session.add(mark)
            await session.commit()

    async def cloud115_same_content(self, sha1: str, size: int) -> list[Cloud115File]:
        """索引里内容相同的文件."""
        async with self._session() as session:
            stmt = select(Cloud115File).where(col(Cloud115File.sha1) == sha1, col(Cloud115File.size) == size)
            return list((await session.exec(stmt.order_by(col(Cloud115File.path)))).all())

    async def cloud115_film_originals(self, match_key: str) -> list[Cloud115Original]:
        """这部片在 115 上的全部原档."""
        async with self._session() as session:
            stmt = select(Cloud115Original).where(col(Cloud115Original.match_key) == match_key)
            return list((await session.exec(stmt.order_by(col(Cloud115Original.path)))).all())

    async def cloud115_pack_keys(self, file_ids: Collection[str]) -> dict[str, PackKey]:
        """``file_ids`` 里我们自己打的包 (重新打包的、弃置时打的) 各用哪把钥匙."""
        found: dict[str, PackKey] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(file_ids)):
                repacked = select(Cloud115Original).where(col(Cloud115Original.remote_id).in_(chunk))
                for row in (await session.exec(repacked)).all():
                    found[row.remote_id or ""] = PackKey(row.key_id, None)
                discarded = select(DiscardPack).where(col(DiscardPack.remote_id).in_(chunk))
                for pack in (await session.exec(discarded)).all():
                    found[pack.remote_id or ""] = PackKey(pack.key_id, pack.password_id)
        return found

    async def cloud115_originals_of(self, file_ids: Collection[str]) -> list[Cloud115Original]:
        """``file_ids`` 是第一卷或新包的那些原档."""
        rows: list[Cloud115Original] = []
        async with self._session() as session:
            for chunk in chunks(sorted(file_ids)):
                stmt = select(Cloud115Original).where(
                    or_(col(Cloud115Original.source_id).in_(chunk), col(Cloud115Original.remote_id).in_(chunk))
                )
                rows.extend((await session.exec(stmt)).all())
        return rows

    # --- 弃置的包 ---

    async def discard_packs_of(self, number: str, variant: str) -> list[DiscardPack]:
        """一部片正式登记、没有退役的弃置包."""
        async with self._session() as session:
            stmt = select(DiscardPack).where(
                folded(col(DiscardPack.number), number.casefold()) == number.casefold(),
                col(DiscardPack.variant) == variant,
                *_registered(),
            )
            return list((await session.exec(stmt.order_by(col(DiscardPack.path)))).all())

    async def unsent_discards(self) -> list[UnsentFilm]:
        """弃置状态、还有包没传到 115 的影片, 先弃置的在前."""
        async with self._session() as session:
            connection = await session.connection()
            waiting = sa_select(
                col(DiscardPack.number), col(DiscardPack.variant), func.sum(col(DiscardPack.size))
            ).where(*_registered(), col(DiscardPack.remote_id).is_(None))
            grouped = waiting.group_by(col(DiscardPack.number), col(DiscardPack.variant))
            sizes: Counter[tuple[str, str]] = Counter()  # (fork, Q416) 大小写在 Python 里折: 全角字母也对得上
            for number, variant, size in await connection.execute(grouped):
                sizes[number.casefold(), variant] += int(size or 0)
            if not sizes:
                return []
            films = sa_select(
                col(Metadata.id), col(Metadata.number), col(Metadata.variant), col(Metadata.discarded_at)
            ).where(col(Metadata.discarded_at).is_not(None))
            rows = (await connection.execute(films.order_by(col(Metadata.discarded_at)))).all()
        return [
            UnsentFilm(metadata_id, number, variant, discarded_at, sizes[number.casefold(), variant])
            for metadata_id, number, variant, discarded_at in rows
            if metadata_id is not None and discarded_at is not None and (number.casefold(), variant) in sizes
        ]

    async def switch_discard_pack(self, metadata_id: int, old_path: str, archive: DiscardedArchive) -> bool:
        """弃置记录里装着 ``old_path`` 这个包的一项改成 ``archive`` (包重新打过, 已登记), 旧包的登记标成已替换.

        影片已不是弃置状态、或记录里没有这个包时返回假, 什么都不写.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            film = await session.get(Metadata, metadata_id)
            if film is None or film.discarded_at is None:
                return False
            record = DiscardRecord.model_validate(film.discard or {})
            places = [old_path in (item.archive_path, item.data_path, item.internal_path) for item in record.archives]
            if not any(places):
                return False
            record.archives = [archive if found else item for item, found in zip(record.archives, places, strict=True)]
            film.discard = record.model_dump(mode="json")
            session.add(film)
            for row in (await session.exec(select(DiscardPack).where(col(DiscardPack.path) == old_path))).all():
                row.state = "replaced"
                session.add(row)
            await session.commit()
            return True
