"""/media/batch/delete HTTP 接线: 计数口径与单条批量删除."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


class TestMediaBatchDelete:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_counts_and_missing(self, client: AsyncClient, seed_library: Repository) -> None:
        first = await seed_library.create_media_file(library_id=1, path="/video/A-1.mp4")
        second = await seed_library.create_media_file(library_id=1, path="/video/B-2.mp4")
        assert first.id is not None and second.id is not None

        resp = await client.post("media/batch/delete", json={"ids": [first.id, second.id, 999_999, second.id]})
        assert resp.status_code == 200
        assert resp.json() == {"deleted": 2, "missing": 1}
        assert await seed_library.get_media_file(first.id) is None
        assert await seed_library.get_media_file(second.id) is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejects_invalid_id_lists(self, client: AsyncClient) -> None:
        """空列表与超上限都是 422."""
        for ids in ([], list(range(1001))):
            assert (await client.post("media/batch/delete", json={"ids": ids})).status_code == 422


class TestMediaBatchRestoreNfo:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_conflicts_while_library_is_locked(
        self, client: AsyncClient, app: FastAPI, seed_library: Repository, tmp_path: Path
    ) -> None:
        """同库整理 / 删除 / 撤回任务持锁时返回 409, 磁盘不动."""
        directory = tmp_path / "ABC-001"
        directory.mkdir()
        (directory / "ABC-001.nfo").write_text("新写出", encoding="utf-8")
        (directory / "ABC-001.nfo.bak").write_text("原件", encoding="utf-8")
        media = await seed_library.create_media_file(library_id=1, path=str(directory / "ABC-001.mp4"))
        assert media.id is not None
        lock = await app.state.runtime.library_locks.get(1)

        async with lock:
            resp = await client.post("media/batch/restore-nfo", json={"ids": [media.id]})

        assert resp.status_code == 409
        assert (directory / "ABC-001.nfo").read_text(encoding="utf-8") == "新写出"
        assert (directory / "ABC-001.nfo.bak").exists()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restores_by_video_path(self, client: AsyncClient, seed_library: Repository, tmp_path: Path) -> None:
        """同名备份覆盖本程序写出的 NFO; 没有备份、多个非同名备份、不存在的 id 各自归类, 不报错."""
        restored_dir = tmp_path / "ABC-001"
        restored_dir.mkdir()
        (restored_dir / "ABC-001.nfo").write_text("新写出", encoding="utf-8")
        (restored_dir / "ABC-001.nfo.bak").write_text("原件", encoding="utf-8")
        renamed_dir = tmp_path / "ABC-002"
        renamed_dir.mkdir()
        (renamed_dir / "movie.nfo.bak").write_text("原件", encoding="utf-8")
        ambiguous_dir = tmp_path / "ABC-003"
        ambiguous_dir.mkdir()
        for name in ("a.nfo.bak", "b.nfo.bak"):
            (ambiguous_dir / name).write_text("原件", encoding="utf-8")
        bare_dir = tmp_path / "ABC-004"
        bare_dir.mkdir()
        (bare_dir / "ABC-004.nfo").write_text("新写出", encoding="utf-8")

        ids: list[int] = []
        for directory in (restored_dir, renamed_dir, ambiguous_dir, bare_dir):
            media = await seed_library.create_media_file(library_id=1, path=str(directory / f"{directory.name}.mp4"))
            assert media.id is not None
            ids.append(media.id)

        resp = await client.post("media/batch/restore-nfo", json={"ids": [*ids, 999_999, ids[0]]})
        assert resp.status_code == 200
        assert resp.json() == {
            "restored": [ids[0], ids[1]],
            "no_backup": [ids[3]],
            "ambiguous": [ids[2]],
            "failed": [],
            "missing": [999_999],
        }
        assert (restored_dir / "ABC-001.nfo").read_text(encoding="utf-8") == "原件"
        assert not (restored_dir / "ABC-001.nfo.bak").exists()
        assert (renamed_dir / "movie.nfo").read_text(encoding="utf-8") == "原件"
        assert sorted(p.name for p in ambiguous_dir.iterdir()) == ["a.nfo.bak", "b.nfo.bak"]
        assert (bare_dir / "ABC-004.nfo").read_text(encoding="utf-8") == "新写出"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejects_invalid_id_lists(self, client: AsyncClient) -> None:
        for ids in ([], list(range(1001))):
            assert (await client.post("media/batch/restore-nfo", json={"ids": ids})).status_code == 422
