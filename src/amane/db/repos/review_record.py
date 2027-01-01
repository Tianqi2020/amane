"""(fork) 审核动作记进修改记录, 可退回待审.

记的是审核行和它写进去的值; 放回前逐项核对 (``guard``): 任何一项之后又改过, 整条不退 (审核结论和库里的值同进退).
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from ...undo import Recorder, recording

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
async def reviewing(session: AsyncSession, kind: str, *, batch: str | None = None) -> AsyncGenerator[ReviewRecord]:
    """一次审核动作的记录范围: 改之前 ``watch``, 用 ``commit`` 提交. 同一次批量操作的几条给同一个 ``batch``, 可整批放回."""
    async with recording(session, kind=kind, title="", action="update", batch=batch) as recorder:
        yield ReviewRecord(session, recorder)
