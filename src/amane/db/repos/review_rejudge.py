"""冲突审核「重审」的数据访问: 写审核行并同事务记日志、日志列表与按列撤销. 业务见 ``amane.reviews.rejudge``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Protocol, cast

from sqlmodel import col, delete, func, select

from ...reviews.rejudge.rows import ROW_MODELS, capture, restore, snapshot_of
from ...undo import staged  # (fork)
from ..repo_types import _utcnow
from ..review_rejudge_models import ReviewRejudgeLog, ReviewRejudgePreview
from ..task_ids import since_task
from .base import RepositoryMixinBase, acquire_write_lock, chunks


def _as_utc(value: Any) -> Any:
    """SQLite 读回的时间不带时区: 当作 UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=_utcnow().tzinfo)


if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

    from ...undo import Staged
    from ..models import Metadata


class _MetadataFieldWriter(Protocol):
    async def _write_metadata_fields(
        self,
        session: AsyncSession,
        metadata: Metadata,
        updates: Any,
        *,
        mode: Any,
        records: Staged,
        bypass_locks: bool = False,
    ) -> Any: ...


class RejudgeUndoConflict(Exception):
    """撤销时审核行已不是重审写下的样子 (之后被人改过): 不动."""


class RejudgeLogNotFound(Exception):
    pass


PREVIEW_TTL = timedelta(hours=24)
"""冻结的预估保留多久 (``ReviewRejudgePreview``)."""


class ReviewRejudgeRepoMixin(RepositoryMixinBase):
    async def save_rejudge_preview(self, kind: str, scope: dict[str, Any], rows: list[list[Any]]) -> int:
        """(fork) 存一份冻结的预估范围, 顺手清掉过期的; 返回 ``preview_id``."""
        async with self._write_session() as session:
            await session.exec(
                delete(ReviewRejudgePreview).where(col(ReviewRejudgePreview.created_at) < _utcnow() - PREVIEW_TTL)
            )  # type: ignore[arg-type]
            row = ReviewRejudgePreview(kind=kind, scope=scope, rows=rows)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            assert row.id is not None
            return row.id

    async def get_rejudge_preview(self, preview_id: int) -> ReviewRejudgePreview | None:
        """(fork) 取冻结的预估; 不存在或已过期返回 ``None``."""
        async with self._session() as session:
            row = await session.get(ReviewRejudgePreview, preview_id)
        if row is None or _as_utc(row.created_at) < _utcnow() - PREVIEW_TTL:
            return None
        return row

    async def rejudge_done_rows(self, task_id: int) -> dict[tuple[str, int], tuple[int, str]]:
        """(fork) 这个任务已经写过的行: ``(类别, 行 id) -> (日志 id, 判定结果)``. 被中断后续做时不当成「期间被改过」."""
        async with self._session() as session:
            stmt = select(ReviewRejudgeLog).where(
                col(ReviewRejudgeLog.task_id) == task_id, since_task(col(ReviewRejudgeLog.created_at), task_id)
            )
            logs = (await session.exec(stmt.order_by(col(ReviewRejudgeLog.id)))).all()
        return {(log.kind, log.row_id): (log.id, log.outcome) for log in logs if log.id is not None}

    async def rejudge_rows(
        self,
        table: str,
        *,
        where: Sequence[Any] = (),
        ids: Sequence[int] | None = None,
        metadata_ids: Sequence[int] | None = None,
    ) -> list[Any]:
        """只读取某张审核表的行 (按 id 升序); ``where`` 是调用方用模型列拼的条件, ``ids`` 再限定行 id.

        ``metadata_ids`` 给出时只取这些影片的行; 审核表没有影片列 (如分类重名) 时不属于任何一部影片, 取不到.
        """
        model = ROW_MODELS[table]
        conditions = list(where)
        if metadata_ids is not None and not hasattr(model, "metadata_id"):
            return []
        # 分批只按一种编号; 两种都给时另一种取回后再筛
        key, wanted = ("id", ids) if ids is not None else ("metadata_id", metadata_ids)
        keep = set(metadata_ids) if ids is not None and metadata_ids is not None else None
        parts: list[list[Any]] = [conditions]
        if wanted is not None:
            parts = [[*conditions, col(getattr(model, key)).in_(part)] for part in chunks(sorted(set(wanted)))]
        out: list[Any] = []
        async with self._session() as session:
            for part in parts:
                out.extend((await session.exec(select(model).where(*part).order_by(col(model.id)))).all())
        if keep is not None:
            out = [row for row in out if row.metadata_id in keep]
        return sorted(out, key=lambda row: row.id)

    async def rejudge_apply_row(
        self,
        *,
        task_id: int | None,
        kind: str,
        table: str,
        row_id: int,
        expect_snapshot: str,
        version_columns: Sequence[str],
        change_columns: Sequence[str],
        mutate: Callable[[Any], None],
        outcome: str,
        reason: str,
        follow_ups: Sequence[dict[str, Any]] = (),
        in_transaction: Callable[[AsyncSession], Awaitable[Sequence[dict[str, Any]]]] | None = None,
    ) -> int | None:
        """写锁内核对行版本后改行并记日志 (同一事务). 行不存在或版本变了返回 ``None``, 什么都不写; 否则返回日志 id.

        ``mutate`` 只改行对象 (同步); ``change_columns`` 是它会动的列, 前后值记进日志供撤销.
        ``in_transaction`` 给出时在同一写事务里 (行已改、日志待提交) 做改行之外的写入, 返回的 follow_ups 并进日志;
        它抛错则整个事务回滚 (行不结案、不记日志), 不会留下「行结案了但后半段没做」的状态.
        """
        model = ROW_MODELS[table]
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(model, row_id)
            if row is None or snapshot_of(row, version_columns) != expect_snapshot:
                return None
            before = capture(row, change_columns)
            mutate(row)
            session.add(row)
            after = capture(row, change_columns)
            entry = ReviewRejudgeLog(
                task_id=task_id,
                kind=kind,
                row_table=table,
                row_id=row_id,
                outcome=outcome,
                reason=reason,
                before=before,
                after=after,
                follow_ups=list(follow_ups),
            )
            if in_transaction is not None:
                entry.follow_ups = [*entry.follow_ups, *await in_transaction(session)]
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            return entry.id

    async def add_rejudge_log(
        self,
        *,
        task_id: int | None,
        kind: str,
        table: str,
        row_id: int,
        outcome: str,
        reason: str,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        follow_ups: Sequence[dict[str, Any]] = (),
    ) -> int:
        """只记日志 (改动已由别的事务完成, 如分类重名的合并)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            entry = ReviewRejudgeLog(
                task_id=task_id,
                kind=kind,
                row_table=table,
                row_id=row_id,
                outcome=outcome,
                reason=reason,
                before=before or {},
                after=after or {},
                follow_ups=list(follow_ups),
            )
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            assert entry.id is not None
            return entry.id

    async def append_rejudge_follow_ups(self, log_id: int, follow_ups: Sequence[dict[str, Any]]) -> None:
        """给已记的日志补 ``follow_ups`` (改动的后半段在别的事务里完成后记下, 供撤销用)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            entry = await session.get(ReviewRejudgeLog, log_id)
            if entry is None:
                raise RejudgeLogNotFound(log_id)
            entry.follow_ups = [*entry.follow_ups, *follow_ups]
            session.add(entry)
            await session.commit()

    async def get_rejudge_log(self, log_id: int) -> ReviewRejudgeLog | None:
        async with self._session() as session:
            return await session.get(ReviewRejudgeLog, log_id)

    async def has_live_rejudge_log(self, kind: str, row_ids: Sequence[int]) -> bool:
        """(fork) 这些审核行里有没有还没撤销的重审日志."""
        async with self._session() as session:
            stmt = select(ReviewRejudgeLog.id).where(
                col(ReviewRejudgeLog.kind) == kind,
                col(ReviewRejudgeLog.row_id).in_(row_ids),
                col(ReviewRejudgeLog.undone_at).is_(None),
            )
            return (await session.exec(stmt.limit(1))).first() is not None

    async def list_rejudge_log(
        self,
        *,
        kind: str | None = None,
        task_id: int | None = None,
        row_id: int | None = None,
        row_ids: list[int] | None = None,
        include_undone: bool = True,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[ReviewRejudgeLog], int]:
        conditions = []
        if kind is not None:
            conditions.append(col(ReviewRejudgeLog.kind) == kind)
        if task_id is not None:
            conditions.append(col(ReviewRejudgeLog.task_id) == task_id)
            conditions.append(since_task(col(ReviewRejudgeLog.created_at), task_id))
        if row_id is not None:
            conditions.append(col(ReviewRejudgeLog.row_id) == row_id)
        if row_ids is not None:
            conditions.append(col(ReviewRejudgeLog.row_id).in_(row_ids))
        if not include_undone:
            conditions.append(col(ReviewRejudgeLog.undone_at).is_(None))
        async with self._session() as session:
            stmt = (
                select(ReviewRejudgeLog)
                .where(*conditions)
                .order_by(col(ReviewRejudgeLog.id).desc())
                .offset(offset)
                .limit(limit)
            )
            rows = list((await session.exec(stmt)).all())
            total = (await session.exec(select(func.count()).select_from(ReviewRejudgeLog).where(*conditions))).one()
        return rows, total

    async def undo_rejudge_columns(self, log_id: int) -> ReviewRejudgeLog:
        """按日志把审核行的列还原成改动前 (撤回 / 改写 / 按列记录的自动处理).

        日志不存在抛 ``RejudgeLogNotFound``; 已撤销抛 ``ValueError``; 行已被之后的操作改动 (与日志的「改动后」不一致) 或已不存在抛
        ``RejudgeUndoConflict``, 什么都不写.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            entry = await session.get(ReviewRejudgeLog, log_id)
            if entry is None:
                raise RejudgeLogNotFound(log_id)
            if entry.undone_at is not None:
                raise ValueError("该条已撤销")
            model = ROW_MODELS.get(entry.row_table)
            if model is None or not entry.after:
                raise ValueError("这条记录不能按列撤销")
            row = await session.get(model, entry.row_id)
            if row is None:
                raise RejudgeUndoConflict("审核行已不存在")
            if capture(row, entry.after.keys()) != entry.after:
                raise RejudgeUndoConflict("审核行在重审之后又被改动过, 不能直接撤销")
            restore(row, entry.before)
            if hasattr(row, "updated_at"):
                row.updated_at = _utcnow()
            session.add(row)
            entry.undone_at = _utcnow()
            entry.undo_note = "已还原"
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            return entry

    async def mark_rejudge_undone(self, log_id: int, note: str) -> ReviewRejudgeLog:
        """别处已完成撤销 (如撤销合并) 后给日志盖「已撤销」章."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            entry = await session.get(ReviewRejudgeLog, log_id)
            if entry is None:
                raise RejudgeLogNotFound(log_id)
            entry.undone_at = _utcnow()
            entry.undo_note = note
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            return entry

    async def undo_actor_field_rejudge(self, log_id: int) -> ReviewRejudgeLog:
        """撤销一条自动采用演员字段取值的重审: 审核行列值与演员的值 (经纠正行还原) 一并还原, 同一个写事务.

        审核行在重审之后又被改过、或演员的值已不是当时写入的值时抛 ``RejudgeUndoConflict``, 什么都不写.
        """
        from .actor_field_reviews import revert_corrections_in_session

        async with self._write_session() as session:
            await acquire_write_lock(session)
            entry = await session.get(ReviewRejudgeLog, log_id)
            if entry is None:
                raise RejudgeLogNotFound(log_id)
            if entry.undone_at is not None:
                raise ValueError("该条已撤销")
            follow = next((f for f in entry.follow_ups if f.get("undo") == "actor_corrections"), None)
            if follow is None:
                raise ValueError("这条记录不是演员字段取值重审")
            model = ROW_MODELS.get(entry.row_table)
            row = await session.get(model, entry.row_id) if model is not None else None
            if row is None:
                raise RejudgeUndoConflict("审核行已不存在")
            if capture(row, entry.after.keys()) != entry.after:
                raise RejudgeUndoConflict("审核行在重审之后又被改动过, 不能直接撤销")
            reverted = await revert_corrections_in_session(
                session, str(follow["batch"]), only_ids=[int(i) for i in follow.get("ids", [])]
            )
            if reverted.skipped or reverted.done == 0:
                raise RejudgeUndoConflict("演员的值在重审之后又被改动过, 不能直接撤销: " + "; ".join(reverted.skipped))
            restore(row, entry.before)
            if hasattr(row, "updated_at"):
                row.updated_at = _utcnow()
            session.add(row)
            entry.undone_at = _utcnow()
            entry.undo_note = "已还原审核行与演员的值"
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
            return entry

    async def undo_image_cover_order(self, log_id: int) -> ReviewRejudgeLog:
        """撤销一条调了主选封面的封面重审: 审核行列值与影片的 ``thumb_urls`` 顺序一并还原, 同一个写事务.

        同一部片按组撤时第二行起的日志没有顺序改动 (顺序只在第一行调), 只还原审核行. 审核行或封面顺序在重审之后又被改过时抛
        ``RejudgeUndoConflict``, 什么都不写."""
        from ...lineage.guard import lineage_write
        from ..models import Metadata

        meta_id = 0
        async with lineage_write("cover_rejudge_undo", note="撤销封面重审"), self._write_session() as session:
            await acquire_write_lock(session)
            entry = await session.get(ReviewRejudgeLog, log_id)
            if entry is None:
                raise RejudgeLogNotFound(log_id)
            if entry.undone_at is not None:
                raise ValueError("该条已撤销")
            follow = next((f for f in entry.follow_ups if f.get("undo") == "image_cover_order"), None)
            if follow is None:
                raise ValueError("这条记录不是封面顺序重审")
            model = ROW_MODELS.get(entry.row_table)
            row = await session.get(model, entry.row_id) if model is not None else None
            meta = await session.get(Metadata, follow["metadata_id"])
            if row is None or meta is None:
                raise RejudgeUndoConflict("审核行或影片已不存在")
            if capture(row, entry.after.keys()) != entry.after or list(meta.thumb_urls) != follow["after"]:
                raise RejudgeUndoConflict("审核行或封面顺序在重审之后又被改动过, 不能直接撤销")
            restore(row, entry.before)
            row.updated_at = _utcnow()
            session.add(row)
            meta.thumb_urls = list(follow["before"])
            meta.updated_at = _utcnow()
            session.add(meta)
            meta_id = meta.id or 0
            entry.undone_at = _utcnow()
            entry.undo_note = "已还原审核行与封面顺序"
            session.add(entry)
            await session.commit()
            await session.refresh(entry)
        await self.notify_media_changed(meta_id)
        return entry

    async def undo_nfo_value_rejudge(self, log_id: int) -> ReviewRejudgeLog:
        """撤销一条改了影片取值的 NFO 字段重审: 审核行列值与影片字段值 / 来源 / 锁一并还原, 同一个写事务.

        审核行或影片字段在重审之后又被改过时抛 ``RejudgeUndoConflict``, 什么都不写.
        """
        from ..models import Metadata, NfoFieldReview
        from .metadata import WriteMode, _set_locks

        meta_id = 0
        async with self._write_session() as session, staged(session) as records:  # (fork)
            await acquire_write_lock(session)
            entry = await session.get(ReviewRejudgeLog, log_id)
            if entry is None:
                raise RejudgeLogNotFound(log_id)
            if entry.undone_at is not None:
                raise ValueError("该条已撤销")
            follow = next((f for f in entry.follow_ups if f.get("undo") == "nfo_value"), None)
            if follow is None:
                raise ValueError("这条记录不是取值重审")
            row = await session.get(NfoFieldReview, entry.row_id)
            meta = await session.get(Metadata, follow["metadata_id"])
            if row is None or meta is None:
                raise RejudgeUndoConflict("审核行或影片已不存在")
            field = str(follow["field"])
            if capture(row, entry.after.keys()) != entry.after or getattr(meta, field, None) != follow["after_value"]:
                raise RejudgeUndoConflict("审核行或影片取值在重审之后又被改动过, 不能直接撤销")
            restore(row, entry.before)
            row.updated_at = _utcnow()
            session.add(row)
            sources = dict(meta.field_sources or {})
            if follow.get("before_source") is None:
                sources.pop(field, None)
            else:
                sources[field] = follow["before_source"]
            updates = {**follow["before_updates"], "field_sources": sources}
            writer = cast("_MetadataFieldWriter", self)  # 仓库由各 mixin 拼成, 写字段的方法在 MetadataRepoMixin 上
            await writer._write_metadata_fields(
                session, meta, updates, mode=WriteMode.AUTO, records=records, bypass_locks=True
            )
            _set_locks(meta, follow.get("before_locks") or [])
            if "before_rating" in follow:  # 写字段会按新值重算综合评分: 记的旧评分原样写回
                meta.rating = follow["before_rating"]
            session.add(meta)
            meta_id = follow["metadata_id"]
            entry.undone_at = _utcnow()
            entry.undo_note = "已还原审核行与影片取值"
            session.add(entry)
            await records.commit()
            await session.refresh(entry)
        await self.notify_media_changed(meta_id)
        return entry

    async def settle_unmask_rejudge(
        self,
        row_id: int,
        *,
        snapshot: str,
        columns: Sequence[str],
        record: Any,
        task_id: int | None,
        outcome: str,
        reason: str,
    ) -> int | None:
        """打码还原重审按新规则判出的结果落库 (标题 / 系列): 同一个写事务里核对当前还原记录的行版本, 影片字段仍是记录里的
        还原值且没被锁, 才把字段写成新的还原值、旧记录标取代、新记录另起一行、记日志. 对不上返回 None, 什么都不写.

        ``record`` 是 ``aggregate.unmask.FieldUnmask``. 日志的 ``follow_ups`` 记旧 / 新取值与新记录 id, 撤销见 ``undo_unmask_rejudge``.
        """
        from ..models import Metadata, UnmaskRecord
        from .metadata import WriteMode, _locked_fields_of
        from .unmask import _rows

        meta_id = 0
        async with self._write_session() as session, staged(session) as records:  # (fork)
            await acquire_write_lock(session)
            old = await session.get(UnmaskRecord, row_id)
            if old is None or old.superseded_at is not None or snapshot_of(old, columns) != snapshot:
                return None
            meta = await session.get(Metadata, old.metadata_id)
            field = str(old.field)
            if (
                meta is None
                or field not in ("title", "series")
                or getattr(meta, field, None) != old.restored
                or old.field in _locked_fields_of(meta)
            ):
                return None
            before_value = old.restored
            before = capture(old, columns)
            writer = cast("_MetadataFieldWriter", self)
            await writer._write_metadata_fields(
                session, meta, cast("Any", {field: record.restored}), mode=WriteMode.AUTO, records=records
            )
            now = _utcnow()
            old.superseded_at = now
            session.add(old)
            await session.flush()  # 部分唯一索引: 先落下取代, 再写新行
            new_id: int | None = None
            if record.spans:  # 重算后没有打码处了: 只取代旧记录, 不另写空记录 (与 ``record_unmask`` 一致)
                new = _rows(old.metadata_id, [record], None)[0]
                new.created_at = now
                session.add(new)
                await session.flush()
                new_id = new.id
            meta_id = old.metadata_id
            log = ReviewRejudgeLog(
                task_id=task_id,
                kind="unmask",
                row_table="unmask_records",
                row_id=row_id,
                outcome=outcome,
                reason=reason,
                before=before,
                after={"superseded": True, "new_record_id": new_id, "pending": record.pending},
                follow_ups=[
                    {
                        "undo": "unmask_value",
                        "metadata_id": meta_id,
                        "field": field,
                        "before_value": before_value,
                        "after_value": record.restored,
                        "new_record_id": new_id,
                    }
                ],
            )
            session.add(log)
            await session.flush()
            log_id = log.id
            await records.commit()
        await self.notify_media_changed(meta_id)
        return log_id

    async def undo_unmask_rejudge(self, log_id: int) -> ReviewRejudgeLog:
        """撤销一条打码还原重审: 影片字段改回旧还原值, 新记录标取代、旧记录重新成为当前记录, 同一个写事务.

        新记录已被取代 (之后又重刮 / 人工判定过) 或字段值之后被改过时抛 ``RejudgeUndoConflict``, 什么都不写.
        """
        from ..models import Metadata, UnmaskRecord
        from .metadata import WriteMode, _set_locks

        meta_id = 0
        async with self._write_session() as session, staged(session) as records:  # (fork)
            await acquire_write_lock(session)
            entry = await session.get(ReviewRejudgeLog, log_id)
            if entry is None:
                raise RejudgeLogNotFound(log_id)
            if entry.undone_at is not None:
                raise ValueError("该条已撤销")
            follow = next((f for f in entry.follow_ups if f.get("undo") == "unmask_value"), None)
            if follow is None:
                raise ValueError("这条记录不是打码还原重审")
            old = await session.get(UnmaskRecord, entry.row_id)
            new = await session.get(UnmaskRecord, follow["new_record_id"]) if follow["new_record_id"] else None
            meta = await session.get(Metadata, follow["metadata_id"])
            if old is None or meta is None or (follow["new_record_id"] and new is None):
                raise RejudgeUndoConflict("还原记录或影片已不存在")
            field = str(follow["field"])
            if (new is not None and new.superseded_at is not None) or getattr(meta, field, None) != follow[
                "after_value"
            ]:
                raise RejudgeUndoConflict("还原记录或影片取值在重审之后又被改动过, 不能直接撤销")
            before_locks = list(meta.locked_fields or [])
            writer = cast("_MetadataFieldWriter", self)
            await writer._write_metadata_fields(
                session,
                meta,
                cast("Any", {field: follow["before_value"]}),
                mode=WriteMode.AUTO,
                records=records,
                bypass_locks=True,
            )
            _set_locks(meta, before_locks)  # 程序改值不留锁
            if new is not None:
                new.superseded_at = _utcnow()
                session.add(new)
                await session.flush()
            old.superseded_at = None
            session.add(old)
            meta_id = follow["metadata_id"]
            entry.undone_at = _utcnow()
            entry.undo_note = "已还原影片取值与还原记录"
            session.add(entry)
            await records.commit()
            await session.refresh(entry)
        await self.notify_media_changed(meta_id)
        return entry
