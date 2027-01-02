"""(fork, Q627) 弃置包登记: 退役、原地重写、换包经修改记录取回."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.models import DiscardPack

from ..undo_snapshot import assert_restored, snapshot

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _restore_last(repo: Repository, kind: str) -> None:
    records, _ = await repo.list_undo_records(kind=kind, limit=1)
    assert records, "没有修改记录"
    assert await repo.restore_undo(records[0].id or 0) is not None


def _pack(path: str, password: str, sha1: str) -> DiscardPack:
    return DiscardPack(number="ABC-1", kind="video", path=path, key_id="k", password_id=password, sha1=sha1, size=3)


async def test_retired_packs_can_be_restored(repo: Repository) -> None:
    await repo.activate_discard_packs([_pack("a.rar", "p1", "A")])
    ids = [pack.id for pack in await repo.list_discard_packs() if pack.id is not None]
    before = await snapshot(repo)

    assert await repo.retire_discard_packs(ids) == 1
    await _restore_last(repo, "discard_retire")

    assert_restored(before, await snapshot(repo))


@pytest.mark.parametrize("retired", [False, True])
async def test_rewritten_registration_can_be_restored(repo: Repository, retired: bool) -> None:
    await repo.activate_discard_packs([_pack("a.rar", "p1", "A")])
    if retired:
        await repo.retire_discard_packs([pack.id for pack in await repo.list_discard_packs() if pack.id is not None])
    [old] = await repo.list_discard_packs()
    before = await snapshot(repo)

    await repo.activate_discard_packs([_pack("a.rar", "p2", "B")])
    await _restore_last(repo, "discard_pack_rewrite")

    assert_restored(before, await snapshot(repo))
    [back] = await repo.list_discard_packs()
    assert (back.password_id, back.sha1, back.written_at, back.retired_at) == (
        "p1",
        "A",
        old.written_at,
        old.retired_at,
    )


async def test_switched_pack_can_be_restored(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-1")
    assert meta.id is not None
    video = DiscardedMember(path="ABC-1.mp4", size=1)
    old = DiscardedArchive(library_id=1, archive_path="a.rar", video=video, password_id="p1", key_id="k")
    assert await repo.apply_metadata_discard(meta.id, DiscardRecord(archives=[old]), []) is not None
    before = await snapshot(repo)

    new = old.model_copy(update={"archive_path": "b.rar", "password_id": "p2", "key_id": "k2"})
    assert await repo.switch_discard_pack(meta.id, "a.rar", new)
    await _restore_last(repo, "discard_pack_switch")

    assert_restored(before, await snapshot(repo))
