"""(fork) 回收目录到期清理: 有暂停标记时, 里面是暂停的片或认不出番号的批次不自动删."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from amane.api.models.cleanup import TrashPurgeRequest
from amane.api.routes.cleanup import purge_image_trash
from amane.db.holds import keeps_trash_batch, match_keys
from amane.library.recycle import BATCH_LEDGER_NAME
from amane.library.trash_janitor import held_in_trash, purge_batches, purge_expired
from tests.library.test_recycle import _old_batch

if TYPE_CHECKING:
    from pathlib import Path

KEYS = match_keys("ZZT-901")


@pytest.mark.parametrize(
    ("originals", "kept"),
    [
        (["ZZT-901/ZZT-901.mp4"], True),
        (["x/zzt00901.mp4"], True),
        (["ZZT-902/ZZT-902.mp4"], False),
        (["ZZT-902/poster.jpg"], False),
        (["ZZT-902/ZZT-902.mp4", "misc/holiday.mp4"], True),
        (["holiday.mp4"], True),
        ([], True),
    ],
)
def test_keeps_trash_batch(originals: list[str], kept: bool) -> None:
    assert keeps_trash_batch(originals, KEYS) is kept


def test_no_active_hold_keeps_nothing() -> None:
    assert keeps_trash_batch(["holiday.mp4"], frozenset()) is False


def test_purge_lists_the_batches_it_kept(tmp_path: Path) -> None:
    batch = _old_batch(tmp_path, "b1", age_days=40, size=1)
    summary = purge_expired.sync(tmp_path, retention_days=30, max_bytes=0, keep=lambda originals: True)
    assert batch.exists() and summary.kept == ["b1"] and summary.batches == 0


def _delete_batch(root: Path, name: str, original: str) -> Path:
    batch = _old_batch(root, name, age_days=40, size=1)
    item = {"original": original, "stored": f"{name}/a.bin", "kind": "file", "size": 1, "time": "2026-01-01T00:00:00Z"}
    (batch / BATCH_LEDGER_NAME).write_text(json.dumps(item) + "\n", encoding="utf-8")
    return batch


def test_manual_purge_of_chosen_batches_keeps_held_films(tmp_path: Path) -> None:
    held = _delete_batch(tmp_path, "b1", "ZZT-901/ZZT-901.mp4")
    free = _delete_batch(tmp_path, "b2", "ZZT-902/ZZT-902.mp4")

    summary = purge_batches.sync(tmp_path, ["b1", "b2"], reason="t", keys=KEYS)

    assert held.exists() and not free.exists()
    assert summary.kept == ["b1"] and summary.batches == 1
    assert held_in_trash(held, tmp_path, KEYS) and held_in_trash(held / "a.bin", tmp_path, KEYS)
    assert not held_in_trash(held, tmp_path, frozenset())


@pytest.mark.asyncio
async def test_expired_purge_by_request_keeps_held_films(tmp_path: Path) -> None:
    held = _delete_batch(tmp_path, "b1", "ZZT-901/ZZT-901.mp4")
    free = _delete_batch(tmp_path, "b2", "ZZT-902/ZZT-902.mp4")

    async def keys() -> frozenset[str]:
        return KEYS

    async def get_library(library_id: int) -> SimpleNamespace:
        return SimpleNamespace(path=str(tmp_path))

    async def get_lock(library_id: int) -> asyncio.Lock:
        return asyncio.Lock()

    repo: Any = SimpleNamespace(processing_hold_keys=keys, get_library=get_library)
    runtime: Any = SimpleNamespace(library_locks=SimpleNamespace(get=get_lock))
    config: Any = SimpleNamespace(hot=SimpleNamespace(trash=SimpleNamespace(retention_days=30, max_gb=0)))

    response = await purge_image_trash(1, TrashPurgeRequest(expired=True), repo, runtime, config)

    assert held.exists() and not free.exists()
    assert response.kept == ["b1"] and response.batches == 1
