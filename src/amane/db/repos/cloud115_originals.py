"""(fork) 「原版核实」表 (``cloud115_originals``) 的数据访问. 业务见 ``amane.cloud115.repack``."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypedDict, Unpack

import structlog
from sqlalchemy import and_, case, delete, func, literal, or_, true, update
from sqlalchemy import select as sa_select
from sqlalchemy.orm import aliased
from sqlmodel import col, select

from ...undo import new_batch, recording, staged  # (fork)

from ..cloud115_models import (
    Cloud115File,
    Cloud115KeyHold,
    Cloud115Mark,
    Cloud115Op,
    Cloud115OpKind,
    Cloud115OpStatus,
    Cloud115Original,
    Cloud115OriginalProblem,
    Cloud115OriginalStatus,
    Cloud115OriginalStep,
    Cloud115RepackState,
    DiscardKeyExport,
)
from ..cloud115_sort import Cloud115OriginalSortField, original_order
from ..models import DiscardPack, Metadata, SortOrder
from ..sql_casefold import folded  # (fork)
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from sqlalchemy import ColumnElement, Row
    from sqlmodel.ext.asyncio.session import AsyncSession

    from .cloud115 import FileRow

logger = structlog.get_logger()

_LOGGED_IDS = 500
"""批量重置时日志里逐条列出的上限, 超出的只记条数."""

_REPLACEABLE = (Cloud115OriginalStatus.PENDING, Cloud115OriginalStatus.PROBLEM)
"""还没动过 115 的行: 盘点后跟着索引更新, 旧文件不在了就删掉."""
_BARE = "bare"
"""``cloud115.repack.originals.Cloud115Packing.BARE``."""
logger = structlog.get_logger()

_FINISHED = (Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStatus.PACKED)


@dataclass(frozen=True, slots=True)
class OriginalSeed:
    """按索引挑出来的一份原档."""

    source_id: str
    number: str | None
    match_key: str | None
    cd: int | None
    version: str
    version_folder: str
    origin: str
    path: str
    size: int
    packing: str
    sources: list[dict[str, object]]
    number_picked: bool = False
    problem: Cloud115OriginalProblem | None = None
    """不用下载就看得出的问题."""
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class OriginalQuery:
    status: Cloud115OriginalStatus | None = None
    problem: Cloud115OriginalProblem | None = None
    text: str = ""


@dataclass(frozen=True, slots=True)
class OriginalTotals:
    counts: dict[Cloud115OriginalStatus, int]
    sizes: dict[Cloud115OriginalStatus, int]
    """旧文件的总字节数."""


class OriginalChanges(TypedDict, total=False):
    status: Cloud115OriginalStatus
    step: Cloud115OriginalStep
    problem: Cloud115OriginalProblem | None
    detail: str | None
    path: str
    contents: list[dict[str, object]]
    duration_s: int | None
    duration_checked: bool | None
    width: int | None
    height: int | None
    frame_rate: float | None
    codec: str | None
    pack_name: str | None
    pack_size: int | None
    pack_sha1: str | None
    key_id: str | None
    remote_id: str | None
    uploaded_at: datetime | None


_BLANK = OriginalChanges(
    status=Cloud115OriginalStatus.PENDING,
    step=Cloud115OriginalStep.NEW,
    problem=None,
    detail=None,
    contents=[],
    duration_s=None,
    duration_checked=None,
    width=None,
    height=None,
    frame_rate=None,
    codec=None,
    pack_name=None,
    pack_size=None,
    pack_sha1=None,
    key_id=None,
    remote_id=None,
)


def _contents(sources: Sequence[dict[str, object]]) -> list[tuple[object, object, object]]:
    """是不是同一批内容: 只移动或改名的不算变."""
    return [(item["id"], item["size"], item["sha1"]) for item in sources]


def _resumed(row: Cloud115Original) -> OriginalChanges:
    """再做一次从哪里做起: 新包已经在 115 上的接着换包, 其余从头."""
    if row.step in (Cloud115OriginalStep.UPLOADED, Cloud115OriginalStep.PLACED):
        return OriginalChanges(status=Cloud115OriginalStatus.WORKING, problem=None, detail=None)
    return _BLANK


def _values(seed: OriginalSeed) -> dict[str, object]:
    return {
        "number": seed.number,
        "number_picked": seed.number_picked,
        "match_key": seed.match_key,
        "cd": seed.cd,
        "version": seed.version,
        "version_folder": seed.version_folder,
        "origin": seed.origin,
        "path": seed.path,
        "size": seed.size,
        "packing": seed.packing,
        "sources": seed.sources,
    }


def _flag(row: Cloud115Original, seed: OriginalSeed) -> None:
    """待处理的一份一看就有问题时直接标出来; 用户说过照样做的不标."""
    if _flaggable(row.status, row.accepted, seed):
        row.status, row.problem, row.detail = Cloud115OriginalStatus.PROBLEM, seed.problem, seed.detail


def _flaggable(status: str, accepted: Sequence[str], seed: OriginalSeed) -> bool:
    return status == Cloud115OriginalStatus.PENDING and seed.problem is not None and seed.problem not in accepted


_KIND = "cloud115_original"
"""(fork, Q627) 原版核实表的修改记录种类."""


def _loses_conclusion(row: Cloud115Original, seed: OriginalSeed | None) -> bool:
    """(fork, Q627) 同步要删掉或清空这一行, 而它带着问题说明、用户让照做过的问题或「不再管」."""
    if not (row.problem or row.detail or row.accepted or row.status == Cloud115OriginalStatus.IGNORED):
        return False
    return seed is None or row.match_key != seed.match_key or _contents(row.sources) != _contents(seed.sources)


_SYNC_COLUMNS = (
    "id",
    "source_id",
    "status",
    "step",
    "accepted",
    "number",
    "number_picked",
    "match_key",
    "cd",
    "version",
    "version_folder",
    "origin",
    "path",
    "size",
    "packing",
    "sources",
)
"""``_would_change`` 要看的列: 要比对的 (``_values``) 加上决定走哪个分支的."""


def _still_packed() -> ColumnElement[bool]:
    """装着它的新包还算数: 不属于任何一份的 (弃置时上传的包), 或那一份仍是做完的、换包没撤销."""
    move = (
        select(Cloud115Op.id)
        .where(
            col(Cloud115Op.batch) == -col(Cloud115KeyHold.original_id),
            col(Cloud115Op.kind) == Cloud115OpKind.MOVE,
            col(Cloud115Op.file_id) == col(Cloud115KeyHold.pack_id),
        )
        .correlate(Cloud115KeyHold)
    )
    undone = and_(
        move.where(col(Cloud115Op.status) == Cloud115OpStatus.UNDONE).exists(),
        ~move.where(col(Cloud115Op.status) == Cloud115OpStatus.DONE).exists(),
    )
    finished = (
        select(Cloud115Original.id)
        .where(
            col(Cloud115Original.id) == col(Cloud115KeyHold.original_id),
            col(Cloud115Original.remote_id) == col(Cloud115KeyHold.pack_id),
            col(Cloud115Original.status).in_(_FINISHED),
        )
        .correlate(Cloud115KeyHold)
        .exists()
    )
    return or_(col(Cloud115KeyHold.original_id).is_(None), and_(finished, ~undone))


def _pending_hold() -> ColumnElement[bool]:
    """还等着用户确认的那些: 没确认, 钥匙也没导出过, 文件还在索引里, 新包还算数."""
    return and_(
        _still_packed(),
        col(Cloud115KeyHold.confirmed_at).is_(None),
        col(Cloud115KeyHold.key_id).not_in(select(DiscardKeyExport.key_id)),
        col(Cloud115KeyHold.file_id).in_(select(Cloud115File.id)),
    )


def _would_change(row: Row, seed: OriginalSeed | None) -> bool:
    """这一行同步时会不会被改或删; 分支与 ``cloud115_sync_originals`` 里写入的一一对应 (宁可多判, 不漏判)."""
    if seed is not None and row.status in _FINISHED:  # PLACED 的可能在等钥匙, 撤销过没有要在写的时候查
        return True
    if row.status not in _REPLACEABLE or row.step == Cloud115OriginalStep.PLACED:
        return False
    if seed is None or row.match_key != seed.match_key or _contents(row.sources) != _contents(seed.sources):
        return True
    values = _values(seed)
    return {name: getattr(row, name) for name in values} != values or _flaggable(row.status, row.accepted, seed)


def _changing(rows: Sequence[Row], by_id: dict[str, OriginalSeed]) -> list[tuple[int, OriginalSeed | None]]:
    """挑出要改的行; 已有行对应的挑选结果从 ``by_id`` 里拿掉, 剩下的是新增."""
    changing: list[tuple[int, OriginalSeed | None]] = []
    for row in rows:
        seed = by_id.pop(row.source_id, None)
        # 同一批内容原来认出了分集, 只是别的段做完挪走、现在认不出了: 号不清掉.
        if (
            seed is not None
            and seed.cd is None
            and row.cd is not None
            and _contents(row.sources) == _contents(seed.sources)
        ):
            seed = replace(seed, cd=row.cd)
        if _would_change(row, seed):
            changing.append((row.id, seed))
    return changing


class Cloud115OriginalsRepoMixin(RepositoryMixinBase):
    async def cloud115_packed_ids(self) -> set[str]:
        """115 上已经是我们打的包的文件 id: 重新打包传回的与弃置时上传的."""
        async with self._session() as session:
            repacked = await session.exec(
                select(Cloud115Original.remote_id).where(col(Cloud115Original.remote_id).is_not(None))
            )
            discarded = await session.exec(select(DiscardPack.remote_id).where(col(DiscardPack.remote_id).is_not(None)))
            return {file_id for file_id in (*repacked.all(), *discarded.all()) if file_id}

    async def cloud115_replaced_contents(self) -> dict[tuple[str, int], str]:
        """重新打包换掉 (或留在归档外) 的原文件内容 (SHA-1, 大小) → 装着它的新包的文件 id."""
        stmt = select(col(Cloud115Original.sources), col(Cloud115Original.remote_id)).where(
            col(Cloud115Original.status).in_(_FINISHED), col(Cloud115Original.remote_id).is_not(None)
        )
        async with self._session() as session:
            rows = (await session.exec(stmt)).all()
        return {
            (str(item["sha1"]), int(str(item["size"]))): remote_id
            for sources, remote_id in rows
            for item in sources
            if remote_id is not None and item.get("sha1")
        }

    async def cloud115_sync_originals(self, seeds: Sequence[OriginalSeed]) -> None:
        """按索引更新: 新挑出的加进来, 没动过的跟着索引改 (番号改了就重新来), 不再挑中的删掉. 做了一半与做完的不动."""
        by_id = {seed.source_id: seed for seed in seeds}
        now = datetime.now(UTC)
        columns = [col(getattr(Cloud115Original, name)) for name in _SYNC_COLUMNS]
        async with self._write_session() as session, staged(session) as records:
            light = (await (await session.connection()).execute(sa_select(*columns))).all()
            # 上万行里通常只有个别要改: 比对放线程, 只给要改的取 ORM 对象.
            changing = await asyncio.to_thread(_changing, light, by_id)
            loaded: dict[int | None, Cloud115Original] = {}
            for chunk in chunks([row_id for row_id, _ in changing]):
                stmt = select(Cloud115Original).where(col(Cloud115Original.id).in_(chunk))
                loaded.update({row.id: row for row in (await session.exec(stmt)).all()})
            lost = [row_id for row_id, seed in changing if _loses_conclusion(loaded[row_id], seed)]
            kept = None
            if lost:  # (fork, Q627) 删掉、清空前记下, 可从修改记录取回
                kept = records.new(
                    kind=_KIND,
                    title=f"原版核实表按索引更新, {len(lost)} 份的问题与处理结果被清掉",
                    action="update",
                    entity="cloud115_originals",
                    origin="program",
                )
                await kept.capture_rows("cloud115_originals", "id", lost, full=True)
            for row_id, seed in changing:
                row = loaded[row_id]
                waiting = row.status in _FINISHED and row.step == Cloud115OriginalStep.PLACED  # 旧文件在等钥匙导出
                if waiting and not await self._move_undone(session, row_id, row.remote_id):
                    continue
                if seed is not None and row.status in _FINISHED:  # 换包撤销过, 旧文件又回来了: 不自己再换一遍
                    row.status, row.step, row.detail = (
                        Cloud115OriginalStatus.IGNORED,
                        Cloud115OriginalStep.UPLOADED,
                        "换包撤销过",
                    )
                    row.sqlmodel_update({**_values(seed), "updated_at": now})
                    session.add(row)
                    continue
                if row.status not in _REPLACEABLE or row.step == Cloud115OriginalStep.PLACED:  # 旧文件删到一半的要做完
                    continue
                if seed is None:
                    await session.delete(row)
                    continue
                if row.match_key != seed.match_key or _contents(row.sources) != _contents(seed.sources):
                    row.sqlmodel_update({**_BLANK})
                values = _values(seed)
                if row.model_dump(include=set(values)) != values:
                    row.sqlmodel_update({**values, "updated_at": now})
                _flag(row, seed)
                session.add(row)
            for seed in by_id.values():
                row = Cloud115Original.model_validate({"source_id": seed.source_id, **_values(seed)})
                _flag(row, seed)
                session.add(row)
            if kept is not None:
                await kept.stage()
            await records.commit()

    @staticmethod
    async def _move_undone(session: AsyncSession, original_id: int, remote_id: str | None) -> bool:
        """新包移到位的那一步是不是撤销过, 之后没有再移过."""
        stmt = select(Cloud115Op.status).where(
            col(Cloud115Op.batch) == -original_id,
            col(Cloud115Op.kind) == Cloud115OpKind.MOVE,
            col(Cloud115Op.file_id) == remote_id,
        )
        statuses = set((await session.exec(stmt)).all())
        return Cloud115OpStatus.UNDONE in statuses and Cloud115OpStatus.DONE not in statuses

    async def cloud115_swap_undone(self, original_id: int, remote_id: str) -> bool:
        async with self._session() as session:
            return await self._move_undone(session, original_id, remote_id)

    async def cloud115_original(self, original_id: int) -> Cloud115Original | None:
        async with self._session() as session:
            return await session.get(Cloud115Original, original_id)

    async def cloud115_next_originals(
        self, limit: int, *, skip: Collection[int] = (), levels: Mapping[str, int] | None = None
    ) -> list[Cloud115Original]:
        """接下来要做的: 做了一半的和等着删旧文件的在前; 没打包的视频在最后, 已经在哪个新包里的到时候才认得出; 其余按来源的级别
        (``levels``: 来源名 → 级别, 小的在前), 再按番号.

        换好了、旧文件在等钥匙的 (``step`` 停在 ``PLACED``), 钥匙导出过或待确认的都确认了才回到这里."""
        level = case(levels, value=col(Cloud115Original.version), else_=len(levels)) if levels else literal(0)
        async with self._session() as session:
            stmt = (
                select(Cloud115Original)
                .where(
                    or_(
                        col(Cloud115Original.status).in_(
                            (Cloud115OriginalStatus.WORKING, Cloud115OriginalStatus.PENDING)
                        ),
                        and_(
                            col(Cloud115Original.status).in_(_FINISHED),
                            col(Cloud115Original.step) == Cloud115OriginalStep.PLACED,
                            or_(
                                col(Cloud115Original.key_id).in_(select(DiscardKeyExport.key_id)),
                                col(Cloud115Original.id).not_in(
                                    select(Cloud115KeyHold.original_id).where(
                                        col(Cloud115KeyHold.original_id).is_not(None), _pending_hold()
                                    )
                                ),
                            ),
                        ),
                    ),
                    col(Cloud115Original.id).not_in(list(skip)),
                )
                .order_by(
                    case((col(Cloud115Original.status) == Cloud115OriginalStatus.PENDING, 1), else_=0),
                    case((col(Cloud115Original.packing) == _BARE, 1), else_=0),
                    level,
                    col(Cloud115Original.match_key),
                    col(Cloud115Original.cd),
                    col(Cloud115Original.id),
                )
                .limit(limit)
            )
            return list((await session.exec(stmt)).all())

    async def cloud115_uncompared_originals(self) -> list[Cloud115Original]:
        """已经换好、读得出时长却没有片长可比的. 分集要凑齐才能比, 不在内."""
        async with self._session() as session:
            stmt = select(Cloud115Original).where(
                col(Cloud115Original.status).in_((Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStatus.PACKED)),
                col(Cloud115Original.duration_checked).is_(False),
                col(Cloud115Original.duration_s).is_not(None),
                col(Cloud115Original.number).is_not(None),
                col(Cloud115Original.cd).is_(None),
            )
            return list((await session.exec(stmt)).all())

    async def cloud115_change_original(self, original_id: int, **changes: Unpack[OriginalChanges]) -> Cloud115Original:
        async with self._write_session() as session:
            row = await session.get(Cloud115Original, original_id)
            if row is None:
                raise LookupError(f"原版核实表里没有 {original_id}")
            row.sqlmodel_update({**changes, "updated_at": datetime.now(UTC)})
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def cloud115_reset_originals(
        self,
        ids: Collection[int] | None = None,
        *,
        accept: Cloud115OriginalProblem | None = None,
        only: Collection[Cloud115OriginalStatus] = (Cloud115OriginalStatus.PROBLEM, Cloud115OriginalStatus.IGNORED),
        batch: str | None = None,
    ) -> int:
        """放回待处理, 从头再做. ``accept``: 用户看过这个问题, 让照样往下做. 不传 ``ids`` 时 ``only`` 里的全部放回."""
        changed = 0
        previous: list[str] = []
        async with self._write_session() as session, staged(session) as records:
            kept = None
            for chunk in chunks(sorted(ids)) if ids is not None else [None]:
                stmt = select(Cloud115Original).where(col(Cloud115Original.status).in_(list(only)))
                if chunk is not None:
                    stmt = stmt.where(col(Cloud115Original.id).in_(chunk))
                rows = (await session.exec(stmt)).all()
                # (fork, Q627) 用户点重试的记下来; 启动时把做到一半的排回去不记
                if rows and set(only) != {Cloud115OriginalStatus.WORKING}:
                    kept = kept or records.new(
                        kind=_KIND, title="原版核实表重试", action="update", entity="cloud115_originals", batch=batch
                    )
                    await kept.capture_rows("cloud115_originals", "id", [row.id for row in rows], full=True)
                for row in rows:
                    if accept is not None and accept not in row.accepted:
                        row.accepted = [*row.accepted, accept.value]
                    previous.append(f"{row.id}:{row.status}:{row.problem}")
                    row.sqlmodel_update({**_resumed(row), "updated_at": datetime.now(UTC)})
                    session.add(row)
                    changed += 1
            if kept is not None:
                await kept.stage()
            await records.commit()
        if changed:  # Q491: 打包重试改了哪些原档、改前状态
            logger.info(
                "cloud115 originals reset",
                count=changed,
                accept=accept,
                previous=previous[:_LOGGED_IDS],
                not_listed=max(0, len(previous) - _LOGGED_IDS),
            )
        return changed

    async def cloud115_problem_original_ids(self, problem: Cloud115OriginalProblem) -> list[int]:
        """(fork) 现在停在这个问题上的原档 id."""
        async with self._session() as session:
            stmt = sa_select(col(Cloud115Original.id)).where(
                col(Cloud115Original.problem) == problem,
                col(Cloud115Original.status) == Cloud115OriginalStatus.PROBLEM,
            )
            return [
                value
                for value in (await (await session.connection()).execute(stmt)).scalars().all()
                if value is not None
            ]

    async def cloud115_retry_originals(
        self,
        ids: Collection[int] | None = None,
        *,
        problem: Cloud115OriginalProblem | None = None,
        acceptable: Collection[Cloud115OriginalProblem] = (),
    ) -> int:
        """有问题的、不再管的放回去再做. 不传 ``ids`` 时是有 ``problem`` 的全部. ``acceptable``: 只做这几种, 并记下用户让照样做."""
        chosen: dict[Cloud115OriginalProblem | None, list[int]] = defaultdict(list)
        async with self._session() as session:
            for chunk in chunks(sorted(ids)) if ids is not None else [None]:
                stmt = sa_select(col(Cloud115Original.id), col(Cloud115Original.problem)).where(
                    col(Cloud115Original.status).in_((Cloud115OriginalStatus.PROBLEM, Cloud115OriginalStatus.IGNORED))
                )
                stmt = stmt.where(
                    col(Cloud115Original.id).in_(chunk)
                    if chunk is not None
                    else (col(Cloud115Original.problem) == problem)
                    & (col(Cloud115Original.status) == Cloud115OriginalStatus.PROBLEM)
                )
                for original_id, why in (await (await session.connection()).execute(stmt)).all():
                    found = Cloud115OriginalProblem(why) if why is not None else None
                    if original_id is not None and (not acceptable or found in acceptable):
                        chosen[found if acceptable else None].append(original_id)
        batch = new_batch()  # (fork, Q627) 一次重试分几组放回, 记成一批
        return sum(
            [await self.cloud115_reset_originals(rows, accept=accept, batch=batch) for accept, rows in chosen.items()]
        )

    async def cloud115_ignore_originals(self, ids: Collection[int]) -> int:
        """不再管: 旧文件留着原样, 以后也不挑. 正在做与做完的不改."""
        changed = 0
        async with (
            self._write_session() as session,
            recording(  # (fork, Q627)
                session, kind=_KIND, title="原版核实表设为不再管", action="update", entity="cloud115_originals"
            ) as rec,
        ):
            await rec.capture_rows("cloud115_originals", "id", ids, full=True)
            for chunk in chunks(sorted(ids)):
                result = await session.exec(
                    update(Cloud115Original)
                    .where(col(Cloud115Original.id).in_(chunk), col(Cloud115Original.status).in_(_REPLACEABLE))
                    .values(status=Cloud115OriginalStatus.IGNORED, updated_at=datetime.now(UTC))
                )  # type: ignore[call-overload]
                changed += result.rowcount or 0
            await rec.commit()
        return changed

    async def cloud115_query_originals(
        self,
        query: OriginalQuery,
        *,
        offset: int,
        limit: int,
        sort: Cloud115OriginalSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[Cloud115Original], int]:
        conditions: list[ColumnElement[bool]] = []
        if query.status is not None:
            conditions.append(col(Cloud115Original.status) == query.status)
        if query.problem is not None:
            conditions.append(col(Cloud115Original.problem) == query.problem)
        if text := query.text.strip().casefold():
            conditions.append(
                or_(
                    func.instr(folded(col(Cloud115Original.number), text), text) > 0,
                    func.instr(folded(col(Cloud115Original.path), text), text) > 0,
                )
            )
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(Cloud115Original).where(*conditions))).one()
            stmt = (
                select(Cloud115Original)
                .where(*conditions)
                .order_by(*original_order(sort, order))
                .offset(offset)
                .limit(limit)
            )
            return list((await session.exec(stmt)).all()), int(total)

    async def cloud115_original_totals(self) -> OriginalTotals:
        async with self._session() as session:
            stmt = sa_select(col(Cloud115Original.status), func.count(), func.sum(Cloud115Original.size)).group_by(
                col(Cloud115Original.status)
            )
            rows = (await (await session.connection()).execute(stmt)).all()
        return OriginalTotals(
            {Cloud115OriginalStatus(status): int(count) for status, count, _ in rows},
            {Cloud115OriginalStatus(status): int(size or 0) for status, _, size in rows},
        )

    async def cloud115_original_problems(self) -> dict[Cloud115OriginalProblem, int]:
        async with self._session() as session:
            stmt = (
                sa_select(col(Cloud115Original.problem), func.count())
                .where(col(Cloud115Original.status) == Cloud115OriginalStatus.PROBLEM)
                .group_by(col(Cloud115Original.problem))
            )
            rows = (await (await session.connection()).execute(stmt)).all()
        return {Cloud115OriginalProblem(problem): int(count) for problem, count in rows if problem is not None}

    async def cloud115_checked_packs(self, file_ids: Collection[str]) -> set[str]:
        """其中哪些是核实过内容的新包."""
        found: set[str] = set()
        async with self._session() as session:
            for chunk in chunks(sorted(file_ids)):
                stmt = select(Cloud115Original.remote_id).where(
                    col(Cloud115Original.remote_id).in_(chunk),
                    col(Cloud115Original.status) == Cloud115OriginalStatus.VERIFIED,
                )
                found.update(file_id for file_id in (await session.exec(stmt)).all() if file_id)
        return found

    async def cloud115_packed_copies(self, file_ids: Collection[str] | None = None) -> dict[str, str]:
        """索引里的哪些文件原样装在核实过的新包里: 文件 id → 新包的文件 id. 不传 ``file_ids`` 时查全部.

        按 SHA-1 与大小认, 番号也要相同: 番号不同时有一个认错了, 不能当作多余的.
        """
        packed = func.json_each(Cloud115Original.contents).table_valued("value")
        pack = aliased(Cloud115File)
        stmt = (
            sa_select(col(Cloud115File.id), col(pack.id))
            .select_from(Cloud115Original)
            .join(pack, col(pack.id) == col(Cloud115Original.remote_id))
            .join(packed, true())
            .join(
                Cloud115File,
                (col(Cloud115File.sha1) == func.json_extract(packed.c.value, "$.sha1"))
                & (col(Cloud115File.size) == func.json_extract(packed.c.value, "$.size"))
                & (col(Cloud115File.match_key) == col(pack.match_key)),
            )
            .where(
                col(Cloud115Original.status) == Cloud115OriginalStatus.VERIFIED,
                col(Cloud115File.size) > 0,
                col(Cloud115File.is_dir).is_(False),
            )
            .order_by(col(pack.id).desc())
        )
        found: dict[str, str] = {}
        async with self._session() as session:
            connection = await session.connection()
            for chunk in chunks(sorted(file_ids)) if file_ids is not None else [None]:
                chosen = stmt if chunk is None else stmt.where(col(Cloud115File.id).in_(chunk))
                found.update((file_id, pack_id) for file_id, pack_id in (await connection.execute(chosen)).all())
        return found

    async def cloud115_uploaded_since(self, since: datetime) -> int:
        """这个时间之后传完的新包的总字节数."""
        async with self._session() as session:
            stmt = select(func.sum(Cloud115Original.pack_size)).where(col(Cloud115Original.uploaded_at) >= since)
            return int((await session.exec(stmt)).one() or 0)

    async def cloud115_original_siblings(self, row: Cloud115Original) -> list[Cloud115Original]:
        """同一部片、同一版本的其他分集."""
        async with self._session() as session:
            stmt = select(Cloud115Original).where(
                col(Cloud115Original.match_key) == row.match_key,
                col(Cloud115Original.version) == row.version,
                col(Cloud115Original.id) != row.id,
                col(Cloud115Original.cd).is_not(None),
            )
            return list((await session.exec(stmt)).all())

    async def cloud115_runtimes(self, tail: str) -> list[tuple[str, int]]:
        """片库里比对键以 ``tail`` 结尾的各部片: 番号与标称片长 (分钟). 没有片长的不列."""
        numbers = func.replace(func.replace(folded(col(Metadata.number), tail), "-", ""), " ", "")
        # 先只凭番号的索引找到条目: 直接扫表要把每一行体积很大的 ``raw`` 都读一遍.
        ids = select(Metadata.id).where(numbers.endswith(tail, autoescape=True))
        async with self._session() as session:
            stmt = select(Metadata.number, Metadata.runtime).where(col(Metadata.id).in_(ids))
            found = (await session.exec(stmt)).all()
        return [(number, runtime) for number, runtime in found if number and runtime]

    async def cloud115_claim_pack_name(self, original_id: int, name: str) -> Cloud115Original | None:
        """把新包的名字记给这一份. 已被另一份占着时不改, 返回那一份."""
        wanted = name.casefold()
        async with self._write_session() as session:
            taken = (
                await session.exec(
                    select(Cloud115Original).where(
                        folded(col(Cloud115Original.pack_name), wanted) == wanted,
                        col(Cloud115Original.id) != original_id,
                    )
                )
            ).first()
            if taken is not None:
                return taken
            row = await session.get(Cloud115Original, original_id)
            if row is None:
                raise LookupError(f"原版核实表里没有 {original_id}")
            row.pack_name, row.updated_at = name, datetime.now(UTC)
            session.add(row)
            await session.commit()
            return None

    async def cloud115_registered_pack(self, path: str) -> DiscardPack | None:
        """按打包时的本机位置找包登记."""
        async with self._session() as session:
            stmt = select(DiscardPack).where(col(DiscardPack.path) == path, col(DiscardPack.state) == "active")
            return (await session.exec(stmt.order_by(col(DiscardPack.id).desc()).limit(1))).first()

    async def cloud115_repack_state(self) -> Cloud115RepackState:
        async with self._session() as session:
            return await session.get(Cloud115RepackState, 1) or Cloud115RepackState()

    async def cloud115_set_repack_state(
        self, *, running: bool, trial_left: int | None = None, stopped: str | None = None, error: str | None = None
    ) -> None:
        async with self._write_session() as session:
            row = await session.get(Cloud115RepackState, 1) or Cloud115RepackState()
            row.running, row.trial_left, row.stopped, row.error = running, trial_left, stopped, error
            row.updated_at = datetime.now(UTC)
            session.add(row)
            await session.commit()

    async def cloud115_set_repack_folder(self, folder: str | None) -> None:
        async with self._write_session() as session:
            row = await session.get(Cloud115RepackState, 1) or Cloud115RepackState()
            row.folder = folder
            session.add(row)
            await session.commit()

    async def cloud115_count_trial(self, finished: int) -> None:
        """试做又做完了几份."""
        async with self._write_session() as session:
            row = await session.get(Cloud115RepackState, 1)
            if row is not None and row.trial_left is not None:
                row.trial_left = max(0, row.trial_left - finished)
                session.add(row)
                await session.commit()

    async def cloud115_key_cleared(self, file: FileRow, pack_id: str) -> bool:
        """装着 ``file`` 内容的新包 ``pack_id`` 能不能算数, 让它删掉: 钥匙导出过, 或用户对这个文件确认过.

        不能时记进待确认清单."""
        async with self._write_session() as session:
            original, key_id = await self._pack_key(session, pack_id)
            if key_id and await session.get(DiscardKeyExport, key_id) is not None:
                return True
            hold = await session.get(Cloud115KeyHold, (file.id, key_id or ""))
            if hold is not None and (hold.size, hold.sha1) == (file.size, file.sha1):
                if hold.confirmed_at is not None:
                    return True
            else:  # 没记过, 或内容变了: 以前的确认不算
                hold = hold or Cloud115KeyHold(
                    file_id=file.id, key_id=key_id or "", pack_id=pack_id, name="", path="", size=0
                )
                hold.confirmed_at = hold.confirmed_by = hold.statement = None
            hold.pack_id = pack_id
            hold.original_id = original.id if original is not None else None
            hold.number = original.number if original is not None else file.effective_number
            hold.name, hold.path, hold.size, hold.sha1 = file.name, file.path, file.size, file.sha1
            session.add(hold)
            await session.commit()
            return False

    @staticmethod
    async def _pack_key(session: AsyncSession, pack_id: str) -> tuple[Cloud115Original | None, str | None]:
        """(装进新包 ``pack_id`` 的那一份, 新包用的钥匙编号)."""
        original = (
            await session.exec(select(Cloud115Original).where(col(Cloud115Original.remote_id) == pack_id))
        ).first()
        key_id = original.key_id if original is not None else None
        if key_id is None:
            stmt = select(DiscardPack.key_id).where(col(DiscardPack.remote_id) == pack_id)
            key_id = (await session.exec(stmt)).first()
        return original, key_id

    async def cloud115_count_key_held(self, pairs: Sequence[tuple[FileRow, str]]) -> int:
        """(文件, 装着它的新包) 里有几个执行时会因钥匙没导出、没确认过而留着. 只数, 不写."""
        count = 0
        keys: dict[str, tuple[str | None, bool]] = {}
        async with self._session() as session:
            for file, pack_id in pairs:
                if pack_id not in keys:
                    key_id = (await self._pack_key(session, pack_id))[1]
                    exported = bool(key_id) and await session.get(DiscardKeyExport, key_id) is not None
                    keys[pack_id] = (key_id, exported)
                key_id, exported = keys[pack_id]
                if exported:
                    continue
                hold = await session.get(Cloud115KeyHold, (file.id, key_id or ""))
                same = hold is not None and (hold.size, hold.sha1) == (file.size, file.sha1)
                count += not (hold is not None and same and hold.confirmed_at is not None)
        return count

    async def cloud115_void_confirms(self, original_id: int | None, file_ids: Collection[str]) -> None:
        """撤销换包或整理后, 相关旧文件以前的确认作废 (用户改了主意就要重新问). 作废前的确认写进日志."""
        async with self._write_session() as session:
            conditions: list[ColumnElement[bool]] = [
                col(Cloud115KeyHold.file_id).in_(chunk) for chunk in chunks(sorted(set(file_ids)))
            ]
            if original_id is not None:
                conditions.append(col(Cloud115KeyHold.original_id) == original_id)
            for condition in conditions:
                stmt = select(Cloud115KeyHold).where(condition, col(Cloud115KeyHold.confirmed_at).is_not(None))
                for hold in (await session.exec(stmt)).all():
                    logger.info(
                        "cloud115 key hold confirmation voided",
                        file_id=hold.file_id,
                        key_id=hold.key_id,
                        confirmed_by=hold.confirmed_by,
                        confirmed_at=str(hold.confirmed_at),
                        statement=hold.statement,
                    )
                    hold.confirmed_at = hold.confirmed_by = hold.statement = None
                    session.add(hold)
                await session.flush()
            await session.commit()

    async def cloud115_key_holds(self) -> list[tuple[Cloud115KeyHold, Cloud115OriginalStep | None]]:
        """待确认清单, 连同所属那一份现在停在哪一步."""
        async with self._session() as session:
            stmt = (
                select(Cloud115KeyHold, Cloud115Original.step)
                .outerjoin(Cloud115Original, col(Cloud115Original.id) == col(Cloud115KeyHold.original_id))
                .where(_pending_hold())
                .order_by(col(Cloud115KeyHold.number), col(Cloud115KeyHold.path), col(Cloud115KeyHold.file_id))
            )
            rows = (await session.exec(stmt)).all()
            return [(hold, Cloud115OriginalStep(step) if step else None) for hold, step in rows]

    async def cloud115_confirm_holds(self, refs: Collection[tuple[str, str]], *, by: str, statement: str) -> int:
        """用户确认这些旧文件不等钥匙导出也删. 返回记下了几个."""
        changed = 0
        now = datetime.now(UTC)
        async with self._write_session() as session:
            wanted = set(refs)
            for chunk in chunks(sorted({file_id for file_id, _ in wanted})):
                stmt = select(Cloud115KeyHold).where(col(Cloud115KeyHold.file_id).in_(chunk), _pending_hold())
                for hold in (await session.exec(stmt)).all():
                    if (hold.file_id, hold.key_id) not in wanted:
                        continue
                    hold.confirmed_at, hold.confirmed_by, hold.statement = now, by, statement
                    session.add(hold)
                    changed += 1
            await session.commit()
        return changed

    async def note_keys_exported(self, key_ids: Collection[str]) -> None:
        async with self._write_session() as session:
            for key_id in key_ids:
                await session.merge(DiscardKeyExport(key_id=key_id))
            await session.commit()

    async def cloud115_swap_original(
        self,
        original_id: int,
        entry: Cloud115File,
        *,
        status: Cloud115OriginalStatus,
        stays: Collection[str] = (),
        step: Cloud115OriginalStep = Cloud115OriginalStep.SWAPPED,
        detail: str | None = None,
    ) -> Cloud115Original:
        """换完以后一次写好: 索引里旧文件的行换成新包的行, 新包沿用这一份的来源与归档前的位置.

        ``stays``: 没有删、还在 115 上的旧文件 id."""
        async with self._write_session() as session:
            row = await session.get(Cloud115Original, original_id)
            if row is None:
                raise LookupError(f"原版核实表里没有 {original_id}")
            old = [str(item["id"]) for item in row.sources if str(item["id"]) not in stays]
            await session.exec(delete(Cloud115File).where(col(Cloud115File.id).in_(old)))  # type: ignore[call-overload]
            await session.merge(entry)
            mark = await session.get(Cloud115Mark, entry.id) or Cloud115Mark(file_id=entry.id)
            mark.version, mark.origin, mark.manual_number = row.version, row.origin, entry.manual_number
            mark.updated_at = datetime.now(UTC)
            session.add(mark)
            row.status, row.step, row.problem, row.detail = status, step, None, detail
            row.path, row.remote_id, row.updated_at = entry.path, entry.id, datetime.now(UTC)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row
