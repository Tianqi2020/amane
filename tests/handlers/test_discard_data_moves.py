"""(fork) 弃置 / 撤销弃置时, 这部片在项目数据目录里的文件跟着挪进 / 挪出 ``discarded/``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.handlers import DiscardHandler, DiscardRestoreHandler, DiscardRestorePayload
from amane.media.resource_store import DISCARDED_DIRNAME
from tests.handlers.test_discard import _make
from tests.media.test_discard_data import COVER, _put

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_then_restore_moves_cached_files(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``.internal`` 打不成 (115 目录不可用等) 时文件留在 ``discarded/`` 中转, 撤销时挪回."""

    async def unavailable(*_a: object, **_k: object) -> None:
        raise OSError("upload folder unavailable")

    monkeypatch.setattr("amane.handlers.discard.pack_internal", unavailable)
    case = await _make(repo, tmp_path, fake_rar)
    await repo.upsert_metadata(number="ABC-123", thumb_urls=[COVER])
    cover = await _put(resource_store, COVER, b"cover-bytes")
    discard = DiscardHandler(case.repo, case.hot, resource_store=resource_store)

    result = await discard.handle(case.payload())

    assert result.success is True, result.error
    row = await resource_store.get_by_url(COVER)
    assert row is not None and row.file_path.startswith(f"{DISCARDED_DIRNAME}/")
    assert not cover.exists() and resource_store.full_path(row).read_bytes() == b"cover-bytes"

    assert case.metadata.id is not None
    restore = DiscardRestoreHandler(case.repo, case.hot, resource_store=resource_store)
    back = await restore.handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert back.success is True, back.error
    row = await resource_store.get_by_url(COVER)
    assert row is not None and not row.file_path.startswith(f"{DISCARDED_DIRNAME}/")
    assert cover.read_bytes() == b"cover-bytes"


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_only_also_moves_cached_files_back(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unavailable(*_a: object, **_k: object) -> None:
        raise OSError("upload folder unavailable")

    monkeypatch.setattr("amane.handlers.discard.pack_internal", unavailable)
    case = await _make(repo, tmp_path, fake_rar)
    await repo.upsert_metadata(number="ABC-123", thumb_urls=[COVER])
    cover = await _put(resource_store, COVER, b"cover-bytes")
    assert (await DiscardHandler(case.repo, case.hot, resource_store=resource_store).handle(case.payload())).success
    assert case.metadata.id is not None
    for archive in case.archives():
        archive.unlink()  # 压缩包没了才允许只清状态

    restore = DiscardRestoreHandler(case.repo, case.hot, resource_store=resource_store)
    result = await restore.handle(DiscardRestorePayload(metadata_id=case.metadata.id, clear_only=True))

    assert result.success is True, result.error
    assert cover.read_bytes() == b"cover-bytes"


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_without_resource_store_still_works(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    result = await DiscardHandler(case.repo, case.hot).handle(case.payload())

    assert result.success is True, result.error
