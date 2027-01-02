"""(fork) 审核动作记进修改记录, 可退回待审.

记的是审核行和它写进去的值; 放回前逐项核对 (``guard``): 任何一项之后又改过, 整条不退 (审核结论和库里的值同进退).
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...undo import Recorder, recording
from ...undo.capture import Staged
from ..undo_models import UndoRecord

REOPENED = "review_reopened"
"""(fork, Q627) 程序把处理过的审核结论改回待审: 改之前那一行记在这里."""
REVIEW_ACTOR = "review_actor"
"""演员待审 (保留现值 / 是同一人) 的修改记录种类."""
ADOPT_ACTION = "adopt"
"""(fork) 「是同一人」(采用这个站) 那一条的 ``action``: 之后演员刮削改的别名按它记 (``open_adoption``)."""
ALIASES_ACTION = "aliases"
"""(fork) 确认「是同一人」之后演员刮削改的别名行: 随确认一起放回, 不单独整批放回 (``UndoRepoMixin._restore_adoption``)."""

_UNGUARDED = frozenset(
    {
        "updated_at",
        "created_at",
        "rating",
        "locked_fields",
        "user_locked_fields",
        "field_sources",
        "external_ids",
        "operator",
    }
)
"""记账列和派生列: 它们变了不算「这次审核的结果又改过」(锁与来源另按项合并)."""
_TARGETS = {
    "metadata": ("metadata", "metadata_actors", "metadata_directors", "metadata_tags"),
    "actors": ("actors", "actor_aliases", "actor_identity_records"),
}


async def keep_conclusion(records: Staged, table: str, row_id: int, title: str) -> Recorder:
    """(fork, Q627) 在覆盖一条处理过的审核结论**之前**调用; 改完后 ``await`` 返回值的 ``stage()``, 用 ``records.commit()`` 提交."""
    entry = records.new(
        kind=REOPENED,
        title=f"审核结论改回待审: {title}",
        action="update",
        entity=table,
        entity_id=row_id,
        origin="program",
    )
    await entry.capture_rows(table, "id", [row_id], full=True)
    return entry


class ReviewRecord:
    def __init__(self, session: AsyncSession, recorder: Recorder) -> None:
        self._session = session
        self._recorder = recorder

    async def watch(self, table: str, row_id: int) -> None:
        """改之前调用: ``table`` 是审核行所在的表、``metadata`` 或 ``actors`` (连同名单关联 / 别名与身份判定)."""
        for name in _TARGETS.get(table, (table,)):
            column = "id" if name == table else "metadata_id" if table == "metadata" else "actor_id"
            await self._recorder.capture_rows(name, column, [row_id], full=True)

    async def watch_aliases(self, actor_id: int) -> None:
        """(fork) 只记一位演员的别名行 (字段撤销后由重算改回, 并进去的别名重算去不掉)."""
        await self._recorder.capture_rows("actor_aliases", "actor_id", [actor_id], full=True)

    def bind(self, session: AsyncSession) -> None:
        """动作分几个事务做的: 改完后换到新事务里取后像."""
        self._session = self._recorder._session = session

    async def commit(self, title: str, entity: str, entity_id: int | None) -> None:
        """提交事务 (代替 ``session.commit``)."""
        recorder = self._recorder
        await recorder.finish()
        guard: list[list[Any]] = []
        aliases: set[int] = set()
        for entry in recorder.entries:
            before, after = entry["before"], entry["after"]
            if entry["t"] == "actor_aliases":
                aliases.add((before or after)["actor_id"])
            if before and after and "id" in after and entry["t"] != "actor_identity_records":
                guard += [
                    [entry["t"], after["id"], column, value]
                    for column, value in after.items()
                    if column not in _UNGUARDED and value != before.get(column)
                ]
        if recorder.entries:
            recorder.payload["guard"] = guard
        if aliases:
            recorder.payload["aliases_after"] = await _alias_names(self._session, aliases)
        recorder.record.title = title
        recorder.record.entity = entity
        recorder.record.entity_id = entity_id
        await recorder.commit()


async def _alias_names(session: AsyncSession, actors: set[int]) -> dict[str, list[str]]:
    from ...undo.rows import select_rows

    out: dict[str, list[str]] = {str(actor): [] for actor in actors}
    for row in await select_rows(session, "actor_aliases", "actor_id", sorted(actors)):
        out[str(row["actor_id"])].append(row["name"])
    return out


@asynccontextmanager
async def reviewing(
    session: AsyncSession, kind: str, *, batch: str | None = None, action: str = "update"
) -> AsyncGenerator[ReviewRecord]:
    """一次审核动作的记录范围: 改之前 ``watch``, 用 ``commit`` 提交. 同一次批量操作的几条给同一个 ``batch``, 可整批放回."""
    async with recording(session, kind=kind, title="", action=action, batch=batch) as recorder:
        yield ReviewRecord(session, recorder)


def is_adoption(record: UndoRecord) -> bool:
    """(fork) 演员待审「是同一人」那一条."""
    return record.kind == REVIEW_ACTOR and record.action == ADOPT_ACTION and record.entity_id is not None


def is_adoption_aliases(record: UndoRecord) -> bool:
    """(fork) 确认「是同一人」之后记下的别名变化."""
    return record.kind == REVIEW_ACTOR and record.action == ALIASES_ACTION


async def open_adoption(session: AsyncSession, actor_id: int) -> UndoRecord | None:
    """(fork) 这位演员最近一次还没放回的「是同一人」确认; 没有返回 None. 放回了一半 (被挡下) 的仍算没放回."""
    stmt = (
        select(UndoRecord)
        .where(
            col(UndoRecord.entity_id) == actor_id,
            col(UndoRecord.entity) == "actors",
            col(UndoRecord.kind) == REVIEW_ACTOR,
            col(UndoRecord.action) == ADOPT_ACTION,
            col(UndoRecord.restored_at).is_(None),
        )
        .order_by(col(UndoRecord.id).desc())
        .limit(1)
    )
    return (await session.exec(stmt)).first()
