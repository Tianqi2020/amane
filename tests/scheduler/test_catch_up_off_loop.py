"""(fork) 补扫清单的比对不占事件循环; 文件没变直接返回."""

import threading
from pathlib import Path

import pytest

from amane.db import Repository
from amane.library import LibraryScan
from amane.scheduler import catch_up


@pytest.mark.asyncio(loop_scope="function")
async def test_comparison_runs_off_the_event_loop_and_unchanged_is_skipped(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    library = await repo.create_library(name="甲", path=str(root))
    assert library.id is not None
    real_key, loads = catch_up._key, []
    threads: set[int] = set()

    def key(path: str) -> str:
        threads.add(threading.get_ident())
        return real_key(path)

    async def register(path: Path, library_id: int) -> None:
        return None

    monkeypatch.setattr(catch_up, "_key", key)
    service = catch_up.CatchUp(repo, tmp_path / "data", register)
    real_load = service._load

    def load(library_id: int):
        loads.append(library_id)
        return real_load(library_id)

    monkeypatch.setattr(service, "_load", load)
    listing = catch_up.Listing([str(root / f"ABC-{i:03}.mp4") for i in range(5)], [], False)
    for _ in range(3):
        await service.observe(library.id, str(root), listing, LibraryScan())
    assert threads and threading.get_ident() not in threads, (threads, threading.get_ident())
    assert len(loads) == 1, loads
