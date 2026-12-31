"""(fork) 启动时清残留的唯一临时名."""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

from amane.utils.replace import sweep_stale_tmp

if TYPE_CHECKING:
    from pathlib import Path


def test_only_old_temp_names_of_this_program_are_removed(tmp_path: Path) -> None:
    (tmp_path / "surfshark").mkdir()
    old = [tmp_path / "fingerprints.json.ab12_cd3.tmp", tmp_path / "surfshark" / "servers.json.zzzzzzz0.tmp"]
    kept = [tmp_path / "fingerprints.json", tmp_path / "other.tmp", tmp_path / "notes.json.short.tmp"]
    fresh = tmp_path / "connections.json.abcdefgh.tmp"
    for path in [*old, *kept, fresh]:
        path.write_text("x", encoding="utf-8")
    past = time.time() - 2 * 86400
    for path in [*old, *kept]:
        os.utime(path, (past, past))
    assert sweep_stale_tmp(tmp_path) == 2
    assert not any(path.exists() for path in old)
    assert all(path.exists() for path in [*kept, fresh])
