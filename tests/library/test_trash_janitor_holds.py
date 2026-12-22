"""(fork) 回收目录到期清理: 有暂停标记时, 里面是暂停的片或认不出番号的批次不自动删."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.holds import keeps_trash_batch, match_keys
from amane.library.trash_janitor import purge_expired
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
