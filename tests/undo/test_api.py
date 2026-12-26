"""(fork) 修改记录接口 (直接调路由函数)."""

from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from amane.api.routes.undo import get_undo_record, list_undo_records, restore_undo_record
from amane.app.runtime import AppRuntime
from amane.db.repository import Repository
from amane.undo import recording

pytestmark = pytest.mark.asyncio(loop_scope="function")

_RUNTIME = cast("AppRuntime", SimpleNamespace(watcher_service=None, config=None))


async def test_list_detail_and_restore(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-001", title="片名")
    assert meta.id is not None
    comment = await repo.create_comment(meta.id, "好看")
    assert comment is not None
    async with (
        repo._write_session() as session,
        recording(
            session, kind="comment", title="删除评论: AAA-001", action="delete", entity="metadata", entity_id=meta.id
        ) as rec,
    ):
        await rec.capture("comments", [comment.id])
        await (await session.connection()).execute(text("DELETE FROM comments"))
        await rec.commit()

    listed = await list_undo_records(repo, entity="metadata", entity_id=meta.id, offset=0, limit=50)
    [item] = listed.items
    assert listed.total == 1 and listed.total_bytes == item.bytes > 0 and item.restored_at is None
    [change] = (await get_undo_record(item.id, repo)).changes
    assert (change.table, change.op, change.label) == ("comments", "delete", "好看")
    assert ("body", "好看", None) in [(c.column, c.before, c.after) for c in change.columns]

    result = await restore_undo_record(item.id, repo, _RUNTIME)
    assert result.restored == 1 and not result.missing
    assert (await restore_undo_record(item.id, repo, _RUNTIME)).already
    [done] = (await list_undo_records(repo, restored=True, offset=0, limit=50)).items
    assert done.id == item.id


async def test_unknown_record_is_404(repo: Repository) -> None:
    for call, extra in ((get_undo_record, ()), (restore_undo_record, (_RUNTIME,))):
        with pytest.raises(HTTPException) as caught:
            await call(99, repo, *extra)
        assert caught.value.status_code == 404
