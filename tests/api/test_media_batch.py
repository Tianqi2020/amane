"""/media/batch/delete HTTP 接线: 计数口径与单条批量删除."""

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
        other = await seed_library.create_media_file(library_id=1, path="/video/C-3.mp4")
        assert first.id is not None and second.id is not None and other.id is not None

        resp = await client.post("media/batch/delete", json={"ids": [first.id, second.id, 999_999, second.id]})
        assert resp.status_code == 200
        assert resp.json() == {"deleted": 2, "missing": 1}
        assert await seed_library.get_media_file(first.id) is None
        assert await seed_library.get_media_file(second.id) is None
        assert await seed_library.get_media_file(other.id) is not None  # 名单外的不动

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

        # 库根取 tmp_path (默认的 "/" 库会让回收目录落在文件系统根上, 没有写权限).
        library = await seed_library.create_library(name="restore", path=str(tmp_path))
        assert library.id is not None
        ids: list[int] = []
        for directory in (restored_dir, renamed_dir, ambiguous_dir, bare_dir):
            media = await seed_library.create_media_file(
                library_id=library.id, path=str(directory / f"{directory.name}.mp4")
            )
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


class TestMediaStereoFormat:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_set_clear_and_missing(self, client: AsyncClient, seed_library: Repository) -> None:
        vr = await seed_library.upsert_metadata(number="VR-001", tags=["VR専用"])
        first = await seed_library.create_media_file(
            library_id=1, path="/v/VR-001.mp4", video_width=3000, video_height=3000, metadata_id=vr.id
        )
        second = await seed_library.create_media_file(library_id=1, path="/v/B-2.mp4")
        assert first.id is not None and second.id is not None

        resp = await client.post(
            "media/batch/stereo-format", json={"ids": [first.id, 999_999, second.id, first.id], "stereo_format": "FSBS"}
        )
        assert resp.status_code == 200
        assert resp.json() == {"updated": [first.id, second.id], "missing": [999_999]}
        got = (await client.get(f"media/{first.id}")).json()
        assert (got["stereo_format"], got["stereo_format_manual"], got["definition"]) == ("FSBS", True, "4K")

        # 清除手动值后恢复自动推导: VR 条目 3000x3000 猜测为上下.
        cleared = await client.post("media/batch/stereo-format", json={"ids": [first.id], "stereo_format": None})
        assert cleared.json() == {"updated": [first.id], "missing": []}
        got = (await client.get(f"media/{first.id}")).json()
        assert (got["stereo_format"], got["stereo_format_manual"], got["definition"]) == ("FTAB", False, "1080p")

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_rejects_invalid_requests(self, client: AsyncClient) -> None:
        bad_bodies = [
            {"ids": [], "stereo_format": "FSBS"},
            {"ids": list(range(1001)), "stereo_format": "FSBS"},
            {"ids": [1], "stereo_format": "SBS"},
            {"ids": [1]},
        ]
        for body in bad_bodies:
            assert (await client.post("media/batch/stereo-format", json=body)).status_code == 422, body

    @pytest.mark.asyncio(loop_scope="function")
    async def test_response_fields_and_patch(self, client: AsyncClient, seed_library: Repository) -> None:
        """列表响应批量取 VR 判定: 非 VR 与未绑定不猜测, 手动 NONE 不被猜测覆盖; PATCH 可设置与清除."""
        vr = await seed_library.upsert_metadata(number="VR-002", tags=["VR専用"])
        plain = await seed_library.upsert_metadata(number="ABC-002", tags=["単体作品"])
        rows = {
            "vr": await seed_library.create_media_file(
                library_id=1,
                path="/v/VR-002.mp4",
                video_width=3840,
                video_height=1920,
                metadata_id=vr.id,
                video_frame_rate=59.94,
            ),
            "plain": await seed_library.create_media_file(
                library_id=1, path="/v/ABC-002.mp4", video_width=3840, video_height=1920, metadata_id=plain.id
            ),
            "unbound": await seed_library.create_media_file(
                library_id=1, path="/v/X-1.mp4", video_width=3840, video_height=1920
            ),
        }
        listed = {item["id"]: item for item in (await client.get("media")).json()["items"]}
        vr_item = listed[rows["vr"].id]
        assert (vr_item["video_width"], vr_item["video_height"], vr_item["video_frame_rate"]) == (3840, 1920, 59.94)
        assert (vr_item["stereo_format"], vr_item["stereo_format_manual"]) == ("FSBS", False)
        assert vr_item["definition"] == "4K"
        for key in ("plain", "unbound"):
            assert listed[rows[key].id]["stereo_format"] is None

        vr_id = rows["vr"].id
        patched = await client.patch(f"media/{vr_id}", json={"stereo_format": "NONE"})
        assert patched.status_code == 200
        assert (patched.json()["stereo_format"], patched.json()["stereo_format_manual"]) == ("NONE", True)
        assert (await client.patch(f"media/{vr_id}", json={"stereo_format": None})).json()["stereo_format"] == "FSBS"
        assert (await client.patch(f"media/{vr_id}", json={"stereo_format": "bogus"})).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_filter_accepts_5k_and_6k(self, client: AsyncClient, seed_library: Repository) -> None:
        vr = await seed_library.upsert_metadata(number="VR-003", tags=["VR専用"])
        six = await seed_library.create_media_file(
            library_id=1, path="/v/VR-003.mp4", video_width=5760, video_height=2880, metadata_id=vr.id
        )
        await seed_library.create_media_file(
            library_id=1, path="/v/VR-004.mp4", video_width=4800, video_height=2400, metadata_id=vr.id
        )
        for value, expected in (("6K", [six.id]), ("6k", [six.id])):
            resp = await client.get("media", params={"definition": value})
            assert [item["id"] for item in resp.json()["items"]] == expected
        assert len((await client.get("media", params={"definition": "5K"})).json()["items"]) == 1
        meta_resp = await client.get("metadata", params={"definition": "6K"})
        assert meta_resp.status_code == 200


class TestRestoreNfoVersion:
    """改写过不止一次的 NFO: 默认回到上一版, 另可回到最早那份."""

    async def _seed(self, repo: Repository, tmp_path: Path) -> tuple[int, Path]:
        directory = tmp_path / "ABC-005"
        directory.mkdir()
        for name, text, day in (
            ("ABC-005.nfo.bak", "最早", 1),
            (f"ABC-005.nfo.{'a' * 12}.bak", "上一版", 2),
            ("ABC-005.nfo", "现在的", 3),
        ):
            path = directory / name
            path.write_text(text, encoding="utf-8")
            os.utime(path, (day * 86_400, day * 86_400))
        library = await repo.create_library(name="versions", path=str(tmp_path))
        assert library.id is not None
        media = await repo.create_media_file(library_id=library.id, path=str(directory / "ABC-005.mp4"))
        assert media.id is not None
        return media.id, directory

    @pytest.mark.parametrize(("version", "text"), [(None, "上一版"), ("previous", "上一版"), ("original", "最早")])
    @pytest.mark.asyncio(loop_scope="function")
    async def test_restores_the_chosen_version(
        self, client: AsyncClient, repo: Repository, tmp_path: Path, version: str | None, text: str
    ) -> None:
        media_id, directory = await self._seed(repo, tmp_path)
        body: dict[str, object] = {"ids": [media_id]}
        if version is not None:
            body["version"] = version

        resp = await client.post("media/batch/restore-nfo", json=body)

        assert resp.json()["restored"] == [media_id]
        assert (directory / "ABC-005.nfo").read_text(encoding="utf-8") == text

    @pytest.mark.asyncio(loop_scope="function")
    async def test_preview_tells_which_day(self, client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
        """还原前要能看到两份各是哪一天的; 预览不动磁盘."""
        media_id, directory = await self._seed(repo, tmp_path)

        resp = await client.post("media/batch/nfo-backups", json={"ids": [media_id]})

        assert resp.status_code == 200
        body = resp.json()
        assert body["previous"]["files"] == 1
        assert body["previous"]["latest"].startswith("1970-01-03")
        assert body["original"]["earliest"].startswith("1970-01-02")
        assert (directory / "ABC-005.nfo").read_text(encoding="utf-8") == "现在的"


class TestRestoreNfoReadsUnderLock:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_uses_the_path_read_after_the_lock(
        self, client: AsyncClient, seed_library: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """第一次读文件行之后、拿到库锁之前视频被挪走: 按新路径还原."""
        old_dir, new_dir = tmp_path / "old" / "ABC-001", tmp_path / "new" / "ABC-001"
        for directory in (old_dir, new_dir):
            directory.mkdir(parents=True)
        (new_dir / "ABC-001.nfo.bak").write_text("原件", encoding="utf-8")
        library = await seed_library.create_library(name="restore", path=str(tmp_path))
        assert library.id is not None
        media = await seed_library.create_media_file(library_id=library.id, path=str(old_dir / "ABC-001.mp4"))
        assert media.id is not None
        read = seed_library.list_media_files
        moved: list[bool] = []

        media_id = media.id
        assert media_id is not None

        async def read_then_move(*args: Any, **kwargs: Any) -> Any:
            rows = await read(*args, **kwargs)
            if not moved:
                moved.append(True)
                await seed_library.update_media_file(media_id, path=str(new_dir / "ABC-001.mp4"))
            return rows

        monkeypatch.setattr(seed_library, "list_media_files", read_then_move)
        resp = await client.post("media/batch/restore-nfo", json={"ids": [media.id]})

        assert resp.status_code == 200, resp.text
        assert resp.json()["restored"] == [media.id]
        assert (new_dir / "ABC-001.nfo").read_text(encoding="utf-8") == "原件"


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_stereo_format_is_one_write(
    client: AsyncClient, seed_library: Repository, monkeypatch: pytest.MonkeyPatch
):
    """(fork) 整批一个写事务, 不逐条开."""
    media = await seed_library.create_media_file(library_id=1, path="/v/C-3.mp4")
    assert media.id is not None

    async def forbidden(*_: object, **__: object):
        raise AssertionError("逐条写")

    monkeypatch.setattr(seed_library, "update_media_file", forbidden)
    resp = await client.post("media/batch/stereo-format", json={"ids": [media.id], "stereo_format": "FSBS"})
    assert resp.json() == {"updated": [media.id], "missing": []}
