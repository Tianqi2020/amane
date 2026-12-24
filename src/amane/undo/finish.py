"""(fork) 放回之后、提交之前的收尾."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord

if TYPE_CHECKING:
    from .restore import RestoreResult

ORPHAN_KIND = "orphan_cleanup"
_FACET_TABLES = {
    "actors": "actor",
    "directors": "director",
    "tags": "tag",
    "studios": "studio",
    "publishers": "publisher",
    "series": "series",
}


async def finish_restore(session: AsyncSession, record: UndoRecord, result: RestoreResult) -> None:
    from ..db.models import FacetKind, FacetRuleChange, Publisher, Series, Studio
    from ..db.repos.facet_helpers import _get_or_create_named
    from ..db.repos.orphans import RESTORED_MARK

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
