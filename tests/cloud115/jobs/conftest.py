from __future__ import annotations

from typing import TYPE_CHECKING

import pytest_asyncio

from amane.config import HotSettings
from amane.config.manager import DiscardConfig, DiscardKey

from ...handlers.test_discard_internal import _discard, _film
from ..repack.bench import KEY, VIDEO
from .bench import JobBench

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

    from ...handlers.test_discard import _Case


class Film:
    """一部有封面缓存、能弃置的片 ``ABC-123``, 连着传输服务."""

    def __init__(self, case: _Case, store: ResourceStore, bench: JobBench) -> None:
        self.case = case
        self.store = store
        self.bench = bench
        assert case.metadata.id is not None
        self.id = case.metadata.id

    def key(self, key: DiscardKey | None) -> None:
        """之后打的包用这把钥匙; 空 = 不加密."""
        config = self.case.hot.discard
        changed = DiscardConfig(
            rar_path=config.rar_path,
            archive_root=config.archive_root,
            recovery_percent=0,
            password=key.password if key is not None else "",
            keys=[key] if key is not None else [],
        )
        self.case.hot.discard = changed
        self.bench.hot = self.bench.hot.model_copy(update={"discard": changed})

    async def discard(self) -> None:
        result = await _discard(self.case, self.store).handle(self.case.payload())
        assert result.success is True, result.error

    @property
    def pack(self) -> Path:
        return self.case.root / "lib" / "ABC-123" / "ABC-123.rar"

    def local(self) -> set[str]:
        root = self.case.root
        return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


@pytest_asyncio.fixture
async def bench(repo: Repository, tmp_path: Path, fake_rar: str, holds_ready: None) -> AsyncGenerator[JobBench]:
    """空片库, 设好了钥匙与取回文件夹 ``tmp_path/取回``."""
    data_dir, home = tmp_path / "bench", tmp_path / "取回"
    data_dir.mkdir()
    home.mkdir()
    discard = DiscardConfig(rar_path=fake_rar, password=KEY.password, keys=[KEY], recovery_percent=0)
    made = JobBench(repo, HotSettings(discard=discard), data_dir)
    made.change(fetch_folder=str(home))
    made.cloud.add("/片/")
    yield made
    await made.service.aclose()


@pytest_asyncio.fixture
async def film(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, holds_ready: None
) -> AsyncGenerator[Film]:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    case.videos[0].write_bytes(VIDEO)
    data_dir = tmp_path / "bench"
    data_dir.mkdir()
    made = Film(case, resource_store, JobBench(repo, case.hot, data_dir))
    made.key(KEY)
    await repo.note_keys_exported([KEY.id])
    await made.bench.scan()
    yield made
    await made.bench.service.aclose()
