"""账号快照、看过记录与差异决定的数据访问 (fork). 业务见 ``amane.javlibrary_sync``.

番号主键是 ``number_key``; 跨来源比对一律 ``fold_key``, 所以按番号查改时在内存里折叠后匹配.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import delete, func
from sqlmodel import col, select

from ...javlibrary_sync.codes import fold_key, number_key
from ..javlibrary_sync_models import (
    JavlibraryDecision,
    JavlibraryRemoteEntry,
    JavlibraryRemoteState,
    WatchMark,
)
from ..models import DiscardPack, Metadata
from .base import RepositoryMixinBase, chunks
from .ownership import owned_by_number, owned_evidence

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

DECISION_PENDING = "pending"
DECISION_DONE = "done"
DECISION_FAILED = "failed"
DECISION_SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class RemoteRow:
    number: str
    video_code: str | None = None
    owned: bool = False
    watched: bool = False
    wanted: bool = False


@dataclass(frozen=True, slots=True)
class WatchRow:
    number: str
    from_emby: bool = False
    emby_last_played_at: datetime | None = None
    javlibrary_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DecisionRow:
    id: int
    batch_id: str
    number: str
    category: str
    action: str
    decided_at: datetime
    status: str
    error: str | None = None
    finished_at: datetime | None = None


def _decision(row: JavlibraryDecision) -> DecisionRow:
    assert row.id is not None
    return DecisionRow(
        id=row.id,
        batch_id=row.batch_id,
        number=row.number,
        category=row.category,
        action=row.action,
        decided_at=row.decided_at,
        status=row.status,
        error=row.error,
        finished_at=row.finished_at,
    )


class JavlibraryDiffRepoMixin(RepositoryMixinBase):
    # --- 账号快照 ---

    async def javlibrary_remote_replace(self, rows: Collection[RemoteRow]) -> None:
        """三份清单都读完后整体替换快照 (首次看到时间保留), 并记下读取时间."""
        now = datetime.now(UTC)
        incoming = {number_key(row.number): row for row in rows}
        async with self._write_session() as session:
            existing = {r.number: r for r in (await session.exec(select(JavlibraryRemoteEntry))).all()}
            for key, item in incoming.items():
                row = existing.get(key) or JavlibraryRemoteEntry(number=key, first_seen_at=now)
                row.video_code = item.video_code
                row.owned, row.watched, row.wanted = item.owned, item.watched, item.wanted
                row.last_seen_at = now
                session.add(row)
            gone = [key for key in existing if key not in incoming]
            for chunk in chunks(gone):
                await session.exec(delete(JavlibraryRemoteEntry).where(col(JavlibraryRemoteEntry.number).in_(chunk)))  # type: ignore[call-overload]
            state = await session.get(JavlibraryRemoteState, 1) or JavlibraryRemoteState(id=1)
            state.read_at = now
            session.add(state)
            await session.commit()

    async def javlibrary_remote_rows(self) -> list[RemoteRow]:
        async with self._session() as session:
            rows = (await session.exec(select(JavlibraryRemoteEntry))).all()
        return [RemoteRow(r.number, r.video_code, r.owned, r.watched, r.wanted) for r in rows]

    async def javlibrary_remote_read_at(self) -> datetime | None:
        async with self._session() as session:
            state = await session.get(JavlibraryRemoteState, 1)
        return state.read_at if state is not None else None

    async def javlibrary_remote_set(
        self,
        number: str,
        *,
        video_code: str | None = None,
        owned: bool | None = None,
        watched: bool | None = None,
        wanted: bool | None = None,
    ) -> None:
        """我们写账号成功后就地更新快照里的这一部. 还没读过账号时不建行 (下次读取会整体建立)."""
        folded = fold_key(number)
        now = datetime.now(UTC)
        async with self._write_session() as session:
            if await session.get(JavlibraryRemoteState, 1) is None:
                return
            key = number_key(number)
            row = await session.get(JavlibraryRemoteEntry, key)
            if row is None:  # 账号清单里的番号写法可能差一个短横线
                keys = (await session.exec(select(JavlibraryRemoteEntry.number))).all()
                other = next((k for k in keys if fold_key(k) == folded), None)
                row = await session.get(JavlibraryRemoteEntry, other) if other is not None else None
            if row is None:
                row = JavlibraryRemoteEntry(number=key, first_seen_at=now)
            row.video_code = video_code or row.video_code
            if owned is not None:
                row.owned = owned
            if watched is not None:
                row.watched = watched
            if wanted is not None:
                row.wanted = wanted
            row.last_seen_at = now
            session.add(row)
            await session.commit()

    # --- 看过 ---

    async def watch_marks(self) -> list[WatchRow]:
        async with self._session() as session:
            rows = (await session.exec(select(WatchMark))).all()
        return [WatchRow(r.number, r.from_emby, r.emby_last_played_at, r.javlibrary_at) for r in rows]

    async def watch_marks_set_emby(
        self, played: Mapping[str, datetime | None], present: Collection[str]
    ) -> tuple[int, int, int]:
        """按 Emby 现状更新 Emby 来源. ``played``: 有观看记录的番号 -> 最后播放时间; ``present``: 这次在 Emby 里见到条目的番号.

        只有条目还在、播放记录没了的才清掉 Emby 来源 (JavLibrary 来源不动). 条目整个不在了 (删了视频、挪走等) 保留原记录:
        第一层没有信息不等于没看过. ``emby_seen_at`` 记最后一次在 Emby 见到这部的时间.
        返回 (新增 Emby 来源, 清掉, 条目不在而保留) 的部数. 只在完整读完 Emby 之后调用."""
        now = datetime.now(UTC)
        incoming = {fold_key(number): (number_key(number), when) for number, when in played.items()}
        seen = {fold_key(number) for number in present} | set(incoming)
        added = removed = kept = 0
        async with self._write_session() as session:
            existing = {fold_key(r.number): r for r in (await session.exec(select(WatchMark))).all()}
            for folded, (key, when) in incoming.items():
                row = existing.get(folded) or WatchMark(number=key)
                if not row.from_emby:
                    added += 1
                row.from_emby, row.emby_last_played_at, row.emby_seen_at = True, when, now
                session.add(row)
            for folded, row in existing.items():
                if folded in incoming or not row.from_emby:
                    continue
                if folded not in seen:
                    kept += 1
                    continue
                removed += 1
                if row.javlibrary_at is None:
                    await session.delete(row)
                else:
                    row.from_emby, row.emby_last_played_at, row.emby_seen_at = False, None, now
                    session.add(row)
            await session.commit()
        return added, removed, kept

    async def watch_marks_set_javlibrary(self, numbers: Collection[str]) -> None:
        """用户选「云端同步到本地」: 记 JavLibrary 来源的看过 (不写 Emby)."""
        now = datetime.now(UTC)
        async with self._write_session() as session:
            for number in numbers:
                key = number_key(number)
                row = await session.get(WatchMark, key) or WatchMark(number=key)
                row.javlibrary_at = now
                session.add(row)
                await session.flush()
            await session.commit()

    async def watch_marks_clear_javlibrary(self, numbers: Collection[str]) -> None:
        """(fork, Q542) 账号没标看过、用户选「云端→本地」: 清掉 JavLibrary 来源的看过; Emby 来源的不动."""
        wanted = {fold_key(number) for number in numbers}
        async with self._write_session() as session:
            for row in (await session.exec(select(WatchMark))).all():
                if fold_key(row.number) not in wanted or row.from_emby:
                    continue
                await session.delete(row)
            await session.commit()

    async def javlibrary_owned_evidence(
        self, metadata_ids: Collection[int], cloud_keys: Collection[str]
    ) -> tuple[set[int], set[str]]:
        """``owned_evidence`` 的仓库入口."""
        async with self._session() as session:
            return await owned_evidence(session, metadata_ids=metadata_ids, cloud_keys=cloud_keys)

    async def javlibrary_local_marks(self, folded: str) -> tuple[bool, bool]:
        """这一个番号 (``fold_key``) 本地现在的 (拥有, 看过)."""
        async with self._session() as session:
            owned = await owned_by_number(session, folded)
        watched = any(
            fold_key(m.number) == folded and (m.from_emby or m.javlibrary_at) for m in await self.watch_marks()
        )
        return owned, watched

    async def javlibrary_uploaded_pack_numbers(self) -> set[str]:
        """弃置包已经传到 115 的番号 (只当辅助信息, 不参与「拥有」判定)."""
        async with self._session() as session:
            rows = (
                await session.exec(select(DiscardPack.number).where(col(DiscardPack.uploaded_at).is_not(None)))
            ).all()
        return set(rows)

    async def javlibrary_metadata_ids(self, folded: Collection[str]) -> set[int]:
        """番号比对键 (``fold_key``) 在 ``folded`` 里的影片 id."""
        if not folded:
            return set()
        async with self._session() as session:
            rows = (await session.exec(select(Metadata.id, Metadata.number))).all()
        return {mid for mid, number in rows if mid is not None and fold_key(number) in folded}

    # --- 决定 ---

    async def javlibrary_decisions_add(
        self,
        batch_id: str,
        items: Sequence[tuple[str, str, str, str]],
        now: datetime,
        *,
        errors: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        """``items`` 是 ``(番号, 类别, 动作, 状态)``; 待执行以外的同时记完成时间. ``errors``: ``(番号, 类别)`` -> 失败原因."""
        async with self._write_session() as session:
            session.add_all(
                JavlibraryDecision(
                    batch_id=batch_id,
                    number=number_key(number),
                    category=category,
                    action=action,
                    decided_at=now,
                    status=status,
                    error=(errors or {}).get((number, category)),
                    finished_at=None if status == DECISION_PENDING else now,
                )
                for number, category, action, status in items
            )
            await session.commit()

    async def javlibrary_decisions(self, statuses: Collection[str] | None = None) -> list[DecisionRow]:
        """按决定时间新到旧."""
        stmt = select(JavlibraryDecision).order_by(
            col(JavlibraryDecision.decided_at).desc(), col(JavlibraryDecision.id).desc()
        )
        if statuses is not None:
            stmt = stmt.where(col(JavlibraryDecision.status).in_(sorted(statuses)))
        async with self._session() as session:
            rows = (await session.exec(stmt)).all()
        return [_decision(row) for row in rows]

    async def javlibrary_decisions_pending(self, ids: Collection[int]) -> set[int]:
        """``ids`` 里仍待执行的 (每次写入前查, 按主键查, 不读整张表)."""
        found: set[int] = set()
        async with self._session() as session:
            for chunk in chunks(sorted(set(ids))):
                stmt = select(JavlibraryDecision.id).where(
                    col(JavlibraryDecision.id).in_(chunk), col(JavlibraryDecision.status) == DECISION_PENDING
                )
                found.update(i for i in (await session.exec(stmt)).all() if i is not None)
        return found

    async def javlibrary_decision_restore(self, rows: Iterable[DecisionRow], status: str, error: str) -> None:
        """写请求已经发出、决定却在发出前后被清掉的: 按原来的内容补一条历史. 还在的行不动."""
        now = datetime.now(UTC)
        async with self._write_session() as session:
            for row in rows:
                # id 可能被新行复用, 批次和番号也对得上才算还在
                kept = await session.get(JavlibraryDecision, row.id)
                if kept is not None and (kept.batch_id, kept.number) == (row.batch_id, row.number):
                    continue
                session.add(
                    JavlibraryDecision(
                        batch_id=row.batch_id,
                        number=row.number,
                        category=row.category,
                        action=row.action,
                        decided_at=row.decided_at,
                        status=status,
                        error=error,
                        finished_at=now,
                    )
                )
            await session.commit()

    async def javlibrary_decision_count(self, status: str) -> int:
        async with self._session() as session:
            stmt = select(func.count()).select_from(JavlibraryDecision).where(col(JavlibraryDecision.status) == status)
            return int((await session.exec(stmt)).one())

    async def javlibrary_decision_finish(self, ids: Collection[int], status: str, error: str | None = None) -> None:
        """只改仍待执行的 (用户可能已经在历史里清掉)."""
        now = datetime.now(UTC)
        async with self._write_session() as session:
            for chunk in chunks(sorted(ids)):
                rows = (
                    await session.exec(
                        select(JavlibraryDecision).where(
                            col(JavlibraryDecision.id).in_(chunk), col(JavlibraryDecision.status) == DECISION_PENDING
                        )
                    )
                ).all()
                for row in rows:
                    row.status, row.error, row.finished_at = status, error, now
                    session.add(row)
            await session.commit()

    async def javlibrary_decisions_delete(self, ids: Collection[int]) -> int:
        removed = 0
        async with self._write_session() as session:
            for chunk in chunks(sorted(set(ids))):
                result = await session.exec(delete(JavlibraryDecision).where(col(JavlibraryDecision.id).in_(chunk)))  # type: ignore[call-overload]
                removed += result.rowcount or 0
            await session.commit()
        return removed
