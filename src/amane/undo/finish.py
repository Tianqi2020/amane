"""(fork) 放回之后、提交之前的收尾."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord

if TYPE_CHECKING:
    from .restore import RestoreResult

_SESSION_NOTE = "会话记录文件在系统回收站里, 要看旧对话内容需在回收站里手动还原"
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


async def finish_restore(
    session: AsyncSession,
    record: UndoRecord,
    result: RestoreResult,
    inserted: list[tuple[str, dict[str, Any], bool]],
    *,
    keep_marked: bool = True,
) -> None:
    """``inserted`` = 本批写回的行 (分批提交时每批收尾一次)."""
    from ..db.models import FacetKind, FacetRuleChange, Publisher, Series, Studio  # 与仓库层成环
    from ..db.repos.facet_helpers import _get_or_create_named  # 顶层导入会和仓库层成环

    if record.kind == "agent_session_delete" and _SESSION_NOTE not in result.notes:
        result.notes.append(_SESSION_NOTE)
    for table, row, root in inserted:
        if table == "metadata":  # 片商 / 发行 / 系列只按名字挂着, 条目可能已被空条目清理删掉
            for column, model in (("studio", Studio), ("publisher", Publisher), ("series", Series)):
                if row.get(column):
                    await _get_or_create_named(session, model, row[column])
        if keep_marked and record.kind == ORPHAN_KIND and root and table in _FACET_TABLES:
            session.add(  # 放回过的不再当空条目清
                FacetRuleChange(
                    kind=FacetKind(_FACET_TABLES[table]),
                    source_name=row["name"],
                    change=RESTORED_MARK,
                    created_at=datetime.now(UTC),
                )
            )
