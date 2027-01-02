"""(fork, Q627) 手动写入、改锁、换来源站记进修改记录: 放回时值、锁、来源一起回来."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import MetadataField
from amane.db.repo_types import WriteMode
from tests.undo_snapshot import assert_restored, snapshot

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_SKIP = {"metadata": ("updated_at",)}
_ENTITIES = ("actors", "studios", "series", "actor_aliases", "directors", "tags", "publishers")
"""手改新建的名字条目由空条目清理收走, 不是这条记录放回的事."""


async def _restore_last(repo: Repository, kind: str) -> None:
    records, _ = await repo.list_undo_records(kind=kind, limit=1)
    assert records, "没有修改记录"
    assert await repo.restore_undo(records[0].id or 0) is not None


async def _seed(repo: Repository) -> int:
    meta = await repo.upsert_metadata(
        number="AB-1", title="原题名", series="甲社", actors=["甲子"], field_sources={"title": "dmm", "series": "dmm"}
    )
    assert meta.id is not None
    return meta.id


async def test_manual_write_can_be_restored_with_its_locks(repo: Repository) -> None:
    meta_id = await _seed(repo)
    before = await snapshot(repo)

    await repo.update_metadata(meta_id, mode=WriteMode.MANUAL, title="手改题名", series="乙社", actors=["乙子"])
    await _restore_last(repo, "film_edit")

    assert_restored(before, await snapshot(repo), allowed=_ENTITIES, columns=_SKIP)


async def test_lock_change_can_be_restored(repo: Repository) -> None:
    meta_id = await _seed(repo)
    await repo.set_metadata_locks(meta_id, [MetadataField.TITLE])
    before = await snapshot(repo)

    await repo.set_metadata_locks(meta_id, [MetadataField.SERIES])
    await _restore_last(repo, "film_locks")

    assert_restored(before, await snapshot(repo), columns=_SKIP)


async def test_source_choice_can_be_restored(repo: Repository) -> None:
    meta_id = await _seed(repo)
    before = await snapshot(repo)

    await repo.choose_field_source(
        meta_id, MetadataField.TITLE, "javbus", "另一个题名", payload_sha256=None, keep_locked=True
    )
    await _restore_last(repo, "film_source")

    assert_restored(before, await snapshot(repo), columns=_SKIP)
