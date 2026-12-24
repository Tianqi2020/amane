"""(fork) 放回之后、提交之前的收尾."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord
from .rows import find_row, update_row

if TYPE_CHECKING:
    from .restore import RestoreResult

ORPHAN_KIND = "orphan_cleanup"
RESTORED_MARK = "orphan_restored"
"""``FacetRuleChange.change``: 放回过的空条目名字记在分类修改记录里 (``source_name`` 是名字), 之后不再当空条目清."""
_FACET_TABLES = {
    "actors": "actor",
    "directors": "director",
    "tags": "tag",
    "studios": "studio",
    "publishers": "publisher",
    "series": "series",
}


async def _stop_restored_tasks(session: AsyncSession, result: RestoreResult) -> None:
    """放回来的任务只是记录: 删时还在排队 / 运行的记为失败, 不让它们自己跑起来."""
    ids = [row["id"] for table, row, _ in result.inserted if table == "tasks"]
    stopped = 0
    for task_id in ids:
        found = await find_row(session, "tasks", {"id": task_id})
        if found and str(found["status"]).lower() in ("queued", "running"):
            status = "FAILED" if str(found["status"]).isupper() else "failed"
            await update_row(session, "tasks", {"id": task_id}, {"status": status})
            stopped += 1
    if stopped:
        result.notes.append(f"{stopped} 个删除时还没跑完的任务按「失败」放回, 需要的话在任务页重试")


async def finish_restore(session: AsyncSession, record: UndoRecord, result: RestoreResult) -> None:
    from ..db.models import FacetKind, FacetRuleChange, Publisher, Series, Studio
    from ..db.repos.facet_helpers import _get_or_create_named

    await _stop_restored_tasks(session, result)
    if record.kind == "agent_session_delete":
        result.notes.append("会话记录文件在系统回收站里, 要看旧对话内容需在回收站里手动还原")
    for table, row, root in result.inserted:
        if table == "metadata":  # 片商 / 发行 / 系列只按名字挂着, 条目可能已被空条目清理删掉
            for column, model in (("studio", Studio), ("publisher", Publisher), ("series", Series)):
                if row.get(column):
                    await _get_or_create_named(session, model, row[column])
        if record.kind == ORPHAN_KIND and root and table in _FACET_TABLES:
            session.add(  # 放回过的不再当空条目清
                FacetRuleChange(
                    kind=FacetKind(_FACET_TABLES[table]),
                    source_name=row["name"],
                    change=RESTORED_MARK,
                    created_at=datetime.now(UTC),
                )
            )
