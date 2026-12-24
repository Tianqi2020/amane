"""(fork) 批量小改动 (收藏、用户标签、性别) 按撤销记录做: 只记这一步真正改了的行, 放回时别的不动.

每 ``BATCH_SIZE`` 个对象一个写事务、一条记录, 同一批次号, 在修改记录里可整批放回.
"""

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager

from sqlmodel.ext.asyncio.session import AsyncSession

from ...undo import BATCH_SIZE, Recorder, new_batch, recording
from ...undo.rows import select_rows
from .base import acquire_write_lock

__all__ = ["capture_links", "in_recorded_batches", "note_new_links"]

type Change[R] = Callable[[AsyncSession, Recorder, Sequence[int]], Awaitable[R]]


async def in_recorded_batches[R](
    write_session: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    ids: Sequence[int],
    change: Change[R],
    *,
    kind: str,
    title: str,
    action: str,
    entity: str,
    batch: str | None,
) -> list[R]:
    """``change`` 负责取前像并改库; 什么都没变的那一批不留记录."""
    batch = batch or (new_batch() if len(ids) > BATCH_SIZE else None)
    results: list[R] = []
    for start in range(0, len(ids), BATCH_SIZE):
        part = ids[start : start + BATCH_SIZE]
        async with write_session() as session:
            await acquire_write_lock(session)
            async with recording(
                session,
                kind=kind,
                title=f"{title} ({len(part)} 项)",
                action=action,
                entity=entity,
                entity_id=part[0] if len(part) == 1 else None,
                batch=batch,
            ) as rec:
                results.append(await change(session, rec, part))
                await rec.commit()
    return results


async def capture_links(
    session: AsyncSession, rec: Recorder, table: str, column: str, ids: Sequence[int]
) -> set[tuple[int, int]]:
    """关联表 (两列复合主键) 现有的行取前像; 返回现有的 ``(对象, 标签)``."""
    await rec.capture(table, ids, column=column)
    return {(row[column], row["user_tag_id"]) for row in await select_rows(session, table, column, ids)}


async def note_new_links(
    session: AsyncSession, rec: Recorder, table: str, column: str, ids: Sequence[int], had: set[tuple[int, int]]
) -> None:
    """改完把新挂上的行记成新增, 放回时摘掉."""
    await session.flush()
    for row in await select_rows(session, table, column, ids):
        if (row[column], row["user_tag_id"]) not in had:
            rec.add({"t": table, "before": None, "after": row, "root": False})
