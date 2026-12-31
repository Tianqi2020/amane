"""/libraries 端点测试"""

import asyncio
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.handlers import scan_duplicates
from amane.handlers.scan_duplicates import SCAN_ONLY_DUPLICATES_ALERT, refresh_scan_only_alerts
from amane.organize import VIDEO_TEMPLATE_DEFAULT
from tests.helpers import requires_symlink

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient, Response

    from amane.db.repository import Repository


def _set_library_path(db_path: Path, library_id: int, path: str) -> None:
    """把库行的路径改成给定写法: 写入侧只落真实路径, 未解析的写法没有别的入口能造出来."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE libraries SET path = ? WHERE id = ?", (path, library_id))


class TestLibraries:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_create_update_delete_refresh_outputs_library_registry(
        self, client: AsyncClient, tmp_path: Path, safe_path: Path
    ):
        """增 / 改路径 / 删库后, 成果清单的库登记同步刷新 (按库根补库 id 要用新库)."""
        from amane.library.outputs import OutputsStore, output_key, set_outputs

        store = OutputsStore(tmp_path / "_data" / "outputs.db")
        previous = set_outputs(store)
        try:
            first, second = safe_path / "lib-a", safe_path / "lib-b"
            first.mkdir()
            second.mkdir()
            created = await client.post("libraries", json={"path": str(first), "scan": False})
            assert created.status_code == 201
            library_id = created.json()["id"]
            assert store.libraries == {output_key(first): library_id}
            patched = await client.patch(f"libraries/{library_id}", json={"path": str(second)})
            assert patched.status_code == 200
            assert store.libraries == {output_key(second): library_id}
            assert (await client.delete(f"libraries/{library_id}")).status_code == 200
            assert store.libraries == {}
        finally:
            set_outputs(previous)
            store.close()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_crud_and_defaults(self, client: AsyncClient, repo: Repository, safe_path: Path):
        empty = await client.get("libraries")
        assert empty.status_code == 200
        assert empty.json()["items"] == []

        target = safe_path / "incoming"
        target.mkdir()
        created = await client.post(
            "libraries", json={"path": str(target), "patterns": ["*.mp4", "*.mkv"], "scan": False}
        )
        assert created.status_code == 201
        body = created.json()
        assert body["path"] == str(target)
        assert body["automation"] == "scrape"
        assert body["ingest"] == "native"
        assert body["cloud_path"] is None
        assert body["name"] == "incoming"
        assert body["move_mode"] == "move"
        assert body["link_template"] is None
        assert body["link_mode"] == "strm"
        assert body["strm_content_template"] is None
        assert body["write_nfo"] is True
        assert set(body["copy_resources"]) == {"thumb", "poster", "extrafanart"}
        assert body["trailer_pattern"] == "(?i)trailer"
        assert body["blacklist_patterns"] == []
        assert body["min_file_size"] == 0
        assert body["subtitle_extensions"] == [".srt", ".ass", ".ssa", ".vtt", ".sub"]
        assert body["video_template"] == VIDEO_TEMPLATE_DEFAULT
        assert body["thumb_template"] is None
        assert body["poster_template"] is None
        lib_id = body["id"]

        listed = await client.get("libraries")
        assert len(listed.json()["items"]) == 1
        one = await client.get(f"libraries/{lib_id}")
        assert one.status_code == 200
        assert one.json()["name"] == "incoming"
        assert (await client.get("libraries/9999")).status_code == 404

        full_dir = safe_path / "full"
        full_dir.mkdir()
        full = await client.post(
            "libraries",
            json={
                "name": "Full Library",
                "path": str(full_dir),
                "automation": "none",
                "recursive": False,
                "patterns": ["*.mp4"],
                "move_mode": "hardlink",
                "video_template": "/out/{number}/{number}.mp4",
                "poster_template": "/out/{number}/poster.jpg",
                "thumb_template": "/out/{number}/thumb.jpg",
                "fanart_template": "/out/{number}/fanart.jpg",
                "blacklist_patterns": ["广告", "(?i)ads[0-9]+"],
                "min_file_size": 10485760,
                "scan": False,
            },
        )
        assert full.status_code == 201
        fbody = full.json()
        assert fbody["name"] == "Full Library"
        assert fbody["move_mode"] == "hardlink"
        assert fbody["video_template"] == "/out/{number}/{number}.mp4"
        assert fbody["blacklist_patterns"] == ["广告", "(?i)ads[0-9]+"]
        assert fbody["min_file_size"] == 10485760

        patched = await client.patch(
            f"libraries/{lib_id}",
            json={
                "move_mode": "symlink",
                "write_nfo": False,
                "copy_resources": ["thumb"],
                "trailer_pattern": "预告",
                "blacklist_patterns": ["广告", "预览"],
                "min_file_size": 0,
                "subtitle_extensions": ["vtt"],
                "link_template": str(safe_path / "emby" / "{number}" / "{number}.{ext}"),
                "link_mode": "symlink",
                "strm_content_template": "/{video_relpath}",
            },
        )
        assert patched.status_code == 200
        pbody = patched.json()
        assert pbody["move_mode"] == "symlink"
        assert pbody["write_nfo"] is False
        assert pbody["copy_resources"] == ["thumb"]
        assert pbody["trailer_pattern"] == "预告"
        assert pbody["blacklist_patterns"] == ["广告", "预览"]
        assert pbody["min_file_size"] == 0
        assert pbody["subtitle_extensions"] == [".vtt"]
        assert pbody["link_mode"] == "symlink"
        assert pbody["link_template"] == str(safe_path / "emby" / "{number}" / "{number}.{ext}")
        assert pbody["strm_content_template"] == "/{video_relpath}"

        cleared_strm = await client.patch(f"libraries/{lib_id}", json={"strm_content_template": "  "})
        assert cleared_strm.status_code == 200
        assert cleared_strm.json()["strm_content_template"] is None

        cleared = await client.patch(f"libraries/{lib_id}", json={"patterns": []})
        assert cleared.status_code == 200
        assert cleared.json()["patterns"] == []

        empty_patch = await client.patch(f"libraries/{lib_id}", json={})
        assert empty_patch.status_code == 422
        assert (await client.patch(f"libraries/{lib_id}", json={"patterns": None})).status_code == 422
        assert (await client.patch("libraries/9999", json={"automation": "none"})).status_code == 404

        await repo.create_media_file(library_id=lib_id, path=str(target / "a.mp4"))
        await repo.create_media_file(library_id=lib_id, path=str(target / "b.mp4"))
        undo = await repo.create_task(TaskType.TEST_MODE_UNDO, {})
        assert (await client.delete(f"libraries/{lib_id}")).status_code == 409  # 撤回排队时不删库
        assert undo.id is not None and await repo.delete_task(undo.id)
        deleted = await client.delete(f"libraries/{lib_id}")
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted_media": 2, "auto_organize_disabled": [], "series_check_disabled": []}
        assert await repo.count_media_files(library_id=lib_id) == 0
        assert await repo.get_library(lib_id) is None
        assert (await client.delete("libraries/9999")).status_code == 404

    @pytest.mark.asyncio(loop_scope="function")
    async def test_create_rejects_illegal_payloads(self, client: AsyncClient, safe_path: Path):
        missing = await client.post("libraries", json={"path": str(safe_path / "does-not-exist")})
        assert missing.status_code == 404
        outside = await client.post("libraries", json={"path": "/etc"})
        assert outside.status_code == 403
        as_file = safe_path / "a-file.txt"
        as_file.write_text("hello")
        assert (await client.post("libraries", json={"path": str(as_file)})).status_code == 400

        target = safe_path / "bad"
        target.mkdir()
        base = {"path": str(target), "scan": False}
        assert (await client.post("libraries", json={**base, "move_mode": "foobar"})).status_code == 422
        assert (await client.post("libraries", json={**base, "link_mode": "foobar"})).status_code == 422
        assert (await client.post("libraries", json={**base, "trailer_pattern": "[unclosed"})).status_code == 422
        assert (
            await client.post("libraries", json={**base, "blacklist_patterns": ["广告", "(ads"]})
        ).status_code == 422
        assert (await client.post("libraries", json={**base, "min_file_size": -1})).status_code == 422
        assert (
            await client.post("libraries", json={**base, "subtitle_extensions": [".srt", "bad ext"]})
        ).status_code == 422
        assert (
            await client.post("libraries", json={**base, "video_template": "{number}[-CD{cd?}.{ext}"})
        ).status_code == 422
        assert (await client.post("libraries", json={**base, "video_template": "{number}].{ext}"})).status_code == 422
        assert (
            await client.post("libraries", json={**base, "video_template": "{mosaic?|uncencored=U}"})
        ).status_code == 422
        assert (
            await client.post("libraries", json={**base, "strm_content_template": "/{video_relpath}\n"})
        ).status_code == 422

        ok_empty_trailer = await client.post("libraries", json={**base, "trailer_pattern": ""})
        assert ok_empty_trailer.status_code == 201
        assert ok_empty_trailer.json()["trailer_pattern"] == ""

        sub_dir = target / "sub-norm"
        sub_dir.mkdir()
        norm = await client.post(
            "libraries", json={"path": str(sub_dir), "subtitle_extensions": ["SRT", ".ass", "srt"], "scan": False}
        )
        assert norm.status_code == 201
        assert norm.json()["subtitle_extensions"] == [".srt", ".ass"]

        off_dir = target / "sub-off"
        off_dir.mkdir()
        off = await client.post("libraries", json={"path": str(off_dir), "subtitle_extensions": [], "scan": False})
        assert off.status_code == 201
        assert off.json()["subtitle_extensions"] == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_allow_all_creates_library_outside_files_dir(self, allow_all_client: AsyncClient, tmp_path: Path):
        target = tmp_path / "nas-share"
        target.mkdir()
        resp = await allow_all_client.post("libraries", json={"path": str(target), "scan": False})
        assert resp.status_code == 201, resp.text
        assert Path(resp.json()["path"]).resolve() == target.resolve()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_path_and_invalid_fields(self, client: AsyncClient, repo: Repository, safe_path: Path):
        lib = await repo.create_library(name="t", path=str(safe_path))
        assert (await client.patch(f"libraries/{lib.id}", json={"path": str(safe_path / "missing")})).status_code == 404

        dangling = await repo.create_library(name="d", path="/nonexistent")
        skipped = await client.patch(f"libraries/{dangling.id}", json={"automation": "none"})
        assert skipped.status_code == 200
        assert skipped.json()["automation"] == "none"

        assert (await client.patch(f"libraries/{lib.id}", json={"blacklist_patterns": ["(ads"]})).status_code == 422
        assert (await client.patch(f"libraries/{lib.id}", json={"min_file_size": -1})).status_code == 422
        assert (
            await client.patch(f"libraries/{lib.id}", json={"video_template": "{number}[-CD{cd?}"})
        ).status_code == 422
        assert (await client.patch(f"libraries/{lib.id}", json={"trailer_pattern": "[unclosed"})).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_create_scan_flag(self, client: AsyncClient, repo: Repository, safe_path: Path):
        scanned = safe_path / "auto-scan"
        scanned.mkdir()
        resp = await client.post("libraries", json={"path": str(scanned), "scan": True})
        assert resp.status_code == 201
        lib_id = resp.json()["id"]
        tasks = await repo.list_tasks(task_types=[TaskType.REFRESH])
        scan_tasks = [t for t in tasks if t.payload.get("library_id") == lib_id]
        assert len(scan_tasks) == 1
        assert scan_tasks[0].payload["scan"] == ["add"]
        assert scan_tasks[0].payload["scrape"] == []
        assert scan_tasks[0].payload["path"] == str(scanned)

        quiet = safe_path / "no-scan"
        quiet.mkdir()
        quiet_resp = await client.post("libraries", json={"path": str(quiet), "scan": False})
        assert quiet_resp.status_code == 201
        quiet_id = quiet_resp.json()["id"]
        still = [
            t for t in await repo.list_tasks(task_types=[TaskType.REFRESH]) if t.payload.get("library_id") == quiet_id
        ]
        assert still == []

    @requires_symlink
    @pytest.mark.asyncio(loop_scope="function")
    async def test_library_path_is_resolved(self, client: AsyncClient, safe_path: Path):
        """库路径解析为真实路径: 符号链接别名与真实路径只能留一种写法, 否则索引与清理清单都按字面路径分家."""
        real = safe_path / "real-movies"
        real.mkdir()
        alias = safe_path / "alias-movies"
        alias.symlink_to(real, target_is_directory=True)

        created = await client.post("libraries", json={"path": str(alias), "scan": False})

        assert created.status_code == 201
        library_id = created.json()["id"]
        assert created.json()["path"] == str(real)

        updated = await client.patch(f"libraries/{library_id}", json={"path": str(alias)})

        assert updated.status_code == 200
        assert updated.json()["path"] == str(real)

    @requires_symlink
    @pytest.mark.asyncio(loop_scope="function")
    async def test_unchanged_library_path_keeps_its_form(self, client: AsyncClient, safe_path: Path, tmp_path: Path):
        """值没变就不改写路径形式.

        库路径与索引行必须同一写法, 而解析只发生在路径真的被改动时: 未解析的库根一经改写,
        既有索引行会全部落到库根之外, 下次扫描就会把同一个文件再登记一遍.
        """
        kept_real = safe_path / "kept-real"
        kept_real.mkdir()
        kept_alias = safe_path / "kept-alias"
        kept_alias.symlink_to(kept_real, target_is_directory=True)

        created = await client.post("libraries", json={"path": str(kept_alias), "scan": False})
        library_id = created.json()["id"]
        _set_library_path(tmp_path / "data" / "amane.db", library_id, str(kept_alias))

        unchanged = await client.patch(f"libraries/{library_id}", json={"path": str(kept_alias)})

        assert unchanged.status_code == 200
        assert unchanged.json()["path"] == str(kept_alias)

        moved_real = safe_path / "moved-real"
        moved_real.mkdir()
        moved_alias = safe_path / "moved-alias"
        moved_alias.symlink_to(moved_real, target_is_directory=True)

        changed = await client.patch(f"libraries/{library_id}", json={"path": str(moved_alias)})

        assert changed.status_code == 200
        assert changed.json()["path"] == str(moved_real)


@pytest.mark.asyncio(loop_scope="function")
async def test_extrafanart_name_template_round_trip(client: AsyncClient, safe_path: Path):
    """剧照文件名模板: 存取值往返, 空值回落默认, 非法写法 422."""
    target = safe_path / "still"
    target.mkdir()
    base = {"path": str(target), "scan": False}

    created = await client.post("libraries", json={**base, "extrafanart_name_template": "{number}-{index_padded}.jpg"})
    assert created.status_code == 201
    assert created.json()["extrafanart_name_template"] == "{number}-{index_padded}.jpg"

    cleared = await client.patch(f"libraries/{created.json()['id']}", json={"extrafanart_name_template": "  "})
    assert cleared.status_code == 200
    assert cleared.json()["extrafanart_name_template"] is None

    for payload in (
        {"extrafanart_name_template": "1.jpg"},
        {"extrafanart_name_template": "gallery/{index}.jpg"},
        {"extrafanart_name_template": "{video_dir}-{index}.jpg"},
    ):
        rejected = await client.post("libraries", json={**base, **payload})
        assert rejected.status_code == 422, payload

    for payload, detail in (
        ({"extrafanart_name_template": "1.jpg"}, "必须含"),
        ({"extrafanart_name_template": "{video_dir}-{index}.jpg"}, "取值是路径"),
    ):
        patched = await client.patch(f"libraries/{created.json()['id']}", json=payload)
        assert patched.status_code == 422, payload
        assert detail in patched.text


class TestAutoOrganize:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_default_off_and_patch_persists(self, client: AsyncClient, repo: Repository, safe_path: Path) -> None:
        """默认关闭; PATCH 后必须从库里读回 (响应字段与 repo 的显式赋值是两处)."""
        target = safe_path / "auto"
        target.mkdir()
        created = await client.post("libraries", json={"path": str(target), "scan": False})

        assert created.status_code == 201
        assert created.json()["auto_organize"] is False
        library_id = created.json()["id"]

        patched = await client.patch(f"libraries/{library_id}", json={"auto_organize": True})

        assert patched.status_code == 200
        assert patched.json()["auto_organize"] is True
        stored = await repo.get_library(library_id)
        assert stored is not None
        assert stored.auto_organize is True

    @pytest.mark.asyncio(loop_scope="function")
    async def test_create_with_flag(self, client: AsyncClient, repo: Repository, safe_path: Path) -> None:
        target = safe_path / "auto-create"
        target.mkdir()
        created = await client.post("libraries", json={"path": str(target), "auto_organize": True, "scan": False})

        assert created.status_code == 201
        assert created.json()["auto_organize"] is True
        stored = await repo.get_library(created.json()["id"])
        assert stored is not None
        assert stored.auto_organize is True


class TestOrganizeTargets:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_validation_and_cleanup(self, client: AsyncClient, repo: Repository, safe_path: Path) -> None:
        async def make(name: str, **extra: object) -> int:
            path = safe_path / name
            path.mkdir(parents=True, exist_ok=True)
            resp = await client.post("libraries", json={"path": str(path), "scan": False, **extra})
            assert resp.status_code == 201, resp.text
            return resp.json()["id"]

        staged = await make("staged")
        pending = await make("pending")
        outer = await make("outer")
        (safe_path / "outer" / "inner").mkdir()
        inner = await make("outer/inner")

        creates: list[tuple[dict[str, object], str]] = [
            ({"series_kind": "single"}, "必须设置「纠错到」"),
            ({"series_kind": "series"}, "必须设置「纠错到」"),
            ({"misfit_target_id": pending}, "不能设置「纠错到」"),
            ({"series_kind": "single", "misfit_target_id": 9999}, "不存在"),
            ({"organize_target_id": 9999}, "不存在"),
            ({"organize_target_id": staged, "move_mode": "copy"}, "必须是「移动」"),
            ({"series_kind": "single", "misfit_target_id": pending, "move_mode": "hardlink"}, "必须是「移动」"),
        ]
        for i, (extra, detail) in enumerate(creates):
            path = safe_path / f"bad{i}"
            path.mkdir()
            resp = await client.post("libraries", json={"path": str(path), "scan": False, **extra})
            assert resp.status_code == 422, extra
            assert detail in resp.text, (extra, resp.text)

        # 目录互相嵌套: 目标在本库之内, 或本库在目标之内.
        nested = [
            (safe_path / "outer" / "inner" / "deeper", {"organize_target_id": outer}),
            (safe_path / "outer", {"series_kind": "single", "misfit_target_id": inner}),
        ]
        for path, extra in nested:
            path.mkdir(exist_ok=True)
            resp = await client.post("libraries", json={"path": str(path), "scan": False, **extra})
            assert resp.status_code == 422, extra
            assert "互相嵌套" in resp.text

        (safe_path / "main").mkdir()
        created = await client.post(
            "libraries",
            json={
                "path": str(safe_path / "main"),
                "scan": False,
                "series_kind": "single",
                "organize_target_id": staged,
                "misfit_target_id": pending,
            },
        )
        assert created.status_code == 201, created.text
        main = created.json()
        assert (main["series_kind"], main["organize_target_id"], main["misfit_target_id"]) == (
            "single",
            staged,
            pending,
        )
        assert (await client.get(f"libraries/{main['id']}")).json()["misfit_target_id"] == pending

        patches: list[tuple[dict[str, object], str]] = [
            ({"organize_target_id": main["id"]}, "不能是本库自己"),
            ({"misfit_target_id": main["id"]}, "不能是本库自己"),
            ({"move_mode": "copy"}, "必须是「移动」"),
            ({"series_kind": "none"}, "不能设置「纠错到」"),
            ({"misfit_target_id": None}, "必须设置「纠错到」"),
            ({"organize_target_id": 9999}, "不存在"),
        ]
        for patch, detail in patches:
            resp = await client.patch(f"libraries/{main['id']}", json=patch)
            assert resp.status_code == 422, patch
            assert detail in resp.text, (patch, resp.text)

        # 不涉及整理去向的修改不受影响; 同时清掉去向则合法.
        assert (await client.patch(f"libraries/{main['id']}", json={"name": "改名"})).status_code == 200
        cleared = await client.patch(
            f"libraries/{main['id']}",
            json={"series_kind": "none", "misfit_target_id": None, "organize_target_id": None, "move_mode": "copy"},
        )
        assert cleared.status_code == 200, cleared.text
        assert (cleared.json()["series_kind"], cleared.json()["organize_target_id"]) == ("none", None)

        # 删去向库后, 指向它的两列置空 (不是 409).
        assert (
            await client.patch(
                f"libraries/{main['id']}",
                json={
                    "move_mode": "move",
                    "organize_target_id": staged,
                    "series_kind": "series",
                    "misfit_target_id": pending,
                },
            )
        ).status_code == 200
        assert (await repo.update_library(main["id"], auto_organize=True)) is not None
        # 源库有整理任务排队时拒绝删去向库, 任务清掉后可以.
        queued = await repo.create_task(TaskType.ORGANIZE, {"library_id": main["id"]})
        busy = await client.delete(f"libraries/{staged}")
        assert busy.status_code == 409 and "改名" in busy.json()["detail"]
        assert queued.id is not None and await repo.delete_task(queued.id)
        deleted_staged = await client.delete(f"libraries/{staged}")
        assert deleted_staged.status_code == 200
        assert deleted_staged.json()["auto_organize_disabled"] == ["改名"]
        deleted_pending = await client.delete(f"libraries/{pending}")
        assert deleted_pending.status_code == 200
        assert deleted_pending.json()["series_check_disabled"] == ["改名"]
        stored = await repo.get_library(main["id"])
        assert stored is not None
        assert (stored.organize_target_id, stored.misfit_target_id) == (None, None)
        assert stored.auto_organize is False and stored.series_kind.value == "none"


class TestSingleLibrarySeriesTemplate:
    """单集库的模板不能引用 `{series}`: 没系列的片会写成 Unknown 目录."""

    DETAIL = "单集库只收没有系列的片"

    @staticmethod
    async def _make(client: AsyncClient, path: Path, **extra: object) -> Response:
        path.mkdir(parents=True, exist_ok=True)
        return await client.post("libraries", json={"path": str(path), "scan": False, **extra})

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        "field, template",
        [
            ("video_template", "{series}/{number}.{ext}"),
            ("video_template", "{studio}/[{series|=杂项}]/{number}.{ext}"),
            ("link_template", "/links/{series}/{number}"),
            ("strm_content_template", "http://x/{series}/{number}"),
            ("thumb_template", "{link_dir}/{series}.jpg"),
            ("poster_template", "{link_dir}/{series}.jpg"),
            ("fanart_template", "{link_dir}/{series}.jpg"),
            ("extrafanart_template", "{link_dir}/{series}"),
            ("extrafanart_name_template", "{series}-{index}.jpg"),
            ("nfo_template", "{link_dir}/{series}.nfo"),
            ("trailer_template", "{link_dir}/{series}.mp4"),
            ("subtitle_template", "{link_dir}/{series}.{ext}"),
        ],
    )
    async def test_create_single_with_series_rejected(
        self, client: AsyncClient, safe_path: Path, field: str, template: str
    ) -> None:
        pending = await self._make(client, safe_path / "pending")
        assert pending.status_code == 201
        resp = await self._make(
            client,
            safe_path / "main",
            series_kind="single",
            misfit_target_id=pending.json()["id"],
            **{field: template},
        )
        assert resp.status_code == 422, resp.text
        assert self.DETAIL in resp.text and "{series}" in resp.text
        assert len((await client.get("libraries")).json()["items"]) == 1

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("kind", ["series", "none"])
    async def test_other_kinds_allow_series(self, client: AsyncClient, safe_path: Path, kind: str) -> None:
        extra: dict[str, object] = {}
        if kind == "series":
            pending = await self._make(client, safe_path / "pending")
            extra["misfit_target_id"] = pending.json()["id"]
        resp = await self._make(
            client, safe_path / "main", series_kind=kind, video_template="{series}/{number}.{ext}", **extra
        )
        assert resp.status_code == 201, resp.text

    @pytest.mark.asyncio(loop_scope="function")
    async def test_single_without_series_allowed(self, client: AsyncClient, safe_path: Path) -> None:
        pending = await self._make(client, safe_path / "pending")
        resp = await self._make(
            client,
            safe_path / "main",
            series_kind="single",
            misfit_target_id=pending.json()["id"],
            video_template="{studio}/{number}.{ext}",
        )
        assert resp.status_code == 201, resp.text

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_judges_merged_state(self, client: AsyncClient, safe_path: Path) -> None:
        pending = (await self._make(client, safe_path / "pending")).json()
        with_series = (await self._make(client, safe_path / "a", video_template="{series}/{number}.{ext}")).json()
        plain = (await self._make(client, safe_path / "b")).json()

        # 只改 series_kind, 模板已含 {series}.
        resp = await client.patch(
            f"libraries/{with_series['id']}", json={"series_kind": "single", "misfit_target_id": pending["id"]}
        )
        assert resp.status_code == 422 and self.DETAIL in resp.text
        # 只改模板加入 {series}, 库本来就是单集库.
        ok = await client.patch(
            f"libraries/{plain['id']}", json={"series_kind": "single", "misfit_target_id": pending["id"]}
        )
        assert ok.status_code == 200, ok.text
        resp = await client.patch(f"libraries/{plain['id']}", json={"nfo_template": "{link_dir}/{series}.nfo"})
        assert resp.status_code == 422 and self.DETAIL in resp.text
        stored = (await client.get(f"libraries/{plain['id']}")).json()
        assert stored["nfo_template"] != "{link_dir}/{series}.nfo"
        # 同一次请求里把单集改回别的口径并保留 {series}: 合法.
        both = await client.patch(
            f"libraries/{plain['id']}",
            json={"series_kind": "none", "misfit_target_id": None, "video_template": "{series}/{number}.{ext}"},
        )
        assert both.status_code == 200, both.text
        # 其它字段的修改不受影响 (库已不是单集库).
        assert (await client.patch(f"libraries/{plain['id']}", json={"name": "改名"})).status_code == 200

    @pytest.mark.asyncio(loop_scope="function")
    async def test_legacy_violating_library_can_change_unrelated_fields(
        self, client: AsyncClient, safe_path: Path, tmp_path: Path
    ) -> None:
        """旧状态已违规的单集库: 只动无关字段 (改名、黑名单) 照常保存; 动到模板或 series_kind 才复核 (Q61)."""
        pending = (await self._make(client, safe_path / "pending")).json()
        legacy = (await self._make(client, safe_path / "old", video_template="{series}/{number}.{ext}")).json()
        # 当前写入侧造不出这种组合 (升级前留下的库): 直接改库行.
        with sqlite3.connect(tmp_path / "data" / "amane.db") as conn:
            conn.execute("UPDATE libraries SET series_kind = 'SINGLE' WHERE id = ?", (legacy["id"],))
        url = f"libraries/{legacy['id']}"
        assert (await client.get(url)).json()["series_kind"] == "single"

        renamed = await client.patch(url, json={"name": "改名"})
        assert renamed.status_code == 200, renamed.text
        black = await client.patch(url, json={"blacklist_patterns": ["sample"]})
        assert black.status_code == 200, black.text
        stored = (await client.get(url)).json()
        assert stored["name"] == "改名" and stored["blacklist_patterns"] == ["sample"]

        # 动到模板但仍含 {series}、或重新提交 series_kind 都要复核.
        resubmit = {"series_kind": "single", "misfit_target_id": pending["id"]}
        for body in ({"video_template": "{series}/{number}/{number}.{ext}"}, resubmit):
            resp = await client.patch(url, json=body)
            assert resp.status_code == 422 and self.DETAIL in resp.text, body
        # 改成不含 {series} 的模板后合法.
        fixed = await client.patch(url, json={"video_template": "{number}/{number}.{ext}"})
        assert fixed.status_code == 200, fixed.text


class TestOrganizeTargetPaths:
    """整理去向填文件夹: 复用根目录相同的库, 否则自动建库."""

    @staticmethod
    async def _create(client: AsyncClient, path: Path, **extra: object) -> dict[str, object]:
        path.mkdir(parents=True, exist_ok=True)
        resp = await client.post("libraries", json={"path": str(path), "scan": False, **extra})
        assert resp.status_code == 201, resp.text
        return resp.json()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_reuse_existing_library_root(self, client: AsyncClient, safe_path: Path) -> None:
        staged = await self._create(client, safe_path / "staged")
        before = (await client.get("libraries")).json()["items"]
        main = await self._create(client, safe_path / "main", organize_target_path=str(safe_path / "staged"))
        assert main["organize_target_id"] == staged["id"]
        assert main["organize_target_path"] == staged["path"]
        assert main["misfit_target_path"] is None
        assert len((await client.get("libraries")).json()["items"]) == len(before) + 1
        # 回显同样出现在 GET 与列表里.
        assert (await client.get(f"libraries/{main['id']}")).json()["organize_target_path"] == staged["path"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_auto_create_target_libraries(self, client: AsyncClient, safe_path: Path) -> None:
        main = await self._create(
            client,
            safe_path / "main",
            name="主库",
            series_kind="single",
            video_template="{number}/{number}.{ext}",
            write_nfo=False,
            copy_resources=["poster"],
            subtitle_template="{link_dir}/sub.{ext}",
            min_file_size=5,
            automation="watch",
            auto_organize=True,
            link_template="{studio}/{number}.strm",
            organize_target_path=str(safe_path / "new" / "done"),
            misfit_target_path=str(safe_path / "new" / "pending"),
        )
        assert (safe_path / "new" / "done").is_dir()
        assert (safe_path / "new" / "pending").is_dir()
        libs = {lib["id"]: lib for lib in (await client.get("libraries")).json()["items"]}
        done = libs[main["organize_target_id"]]
        pending = libs[main["misfit_target_id"]]
        assert (done["name"], pending["name"]) == ("主库-已整理", "主库-待移入系列")
        assert main["organize_target_path"] == done["path"]
        assert main["misfit_target_path"] == pending["path"]
        assert Path(done["path"]) == (safe_path / "new" / "done").resolve()
        # 单集库: 整理到的库去掉 {series}/, 纠错库是系列布局.
        assert done["video_template"] == "{number}/{number}.{ext}"
        assert pending["video_template"] == "{series}/{number}/{number}.{ext}"
        for target in (done, pending):
            assert (target["automation"], target["auto_organize"], target["series_kind"]) == ("none", False, "none")
            assert (target["organize_target_id"], target["misfit_target_id"], target["link_template"]) == (
                None,
                None,
                None,
            )
            assert target["write_nfo"] is False
            assert target["copy_resources"] == ["poster"]
            assert target["subtitle_template"] == "{link_dir}/sub.{ext}"
            assert target["min_file_size"] == 5
            assert target["move_mode"] == "move"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_series_library_layouts_and_name_collision(self, client: AsyncClient, safe_path: Path) -> None:
        await self._create(client, safe_path / "x", name="库-已整理")
        main = await self._create(
            client,
            safe_path / "main",
            name="库",
            series_kind="series",
            video_template="{studio}/{number}.{ext}",
            organize_target_path=str(safe_path / "o"),
            misfit_target_path=str(safe_path / "m"),
        )
        libs = {lib["id"]: lib for lib in (await client.get("libraries")).json()["items"]}
        done, pending = libs[main["organize_target_id"]], libs[main["misfit_target_id"]]
        assert (done["name"], pending["name"]) == ("库-已整理 2", "库-待移入单集")
        assert done["video_template"] == "{series}/{studio}/{number}.{ext}"
        assert pending["video_template"] == "{studio}/{number}.{ext}"
        # 不检查的库: 模板原样.
        plain = await self._create(
            client,
            safe_path / "plain",
            video_template="{series}/{number}.{ext}",
            organize_target_path=str(safe_path / "p"),
        )
        assert {lib["id"]: lib for lib in (await client.get("libraries")).json()["items"]}[plain["organize_target_id"]][
            "video_template"
        ] == "{series}/{number}.{ext}"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_set_clear_and_unchanged(self, client: AsyncClient, safe_path: Path) -> None:
        main = await self._create(client, safe_path / "main", series_kind="none")
        resp = await client.patch(f"libraries/{main['id']}", json={"organize_target_path": str(safe_path / "dest")})
        assert resp.status_code == 200, resp.text
        target_id = resp.json()["organize_target_id"]
        assert target_id is not None
        assert (safe_path / "dest").is_dir()
        # 不传 = 不改; 再填同一个文件夹 = 复用.
        assert (await client.patch(f"libraries/{main['id']}", json={"name": "改"})).json()[
            "organize_target_id"
        ] == target_id
        again = await client.patch(f"libraries/{main['id']}", json={"organize_target_path": str(safe_path / "dest")})
        assert again.json()["organize_target_id"] == target_id
        assert len((await client.get("libraries")).json()["items"]) == 2
        # 空串与 null 都清空 (去向库本身保留).
        for cleared in ("", None):
            await client.patch(f"libraries/{main['id']}", json={"organize_target_path": str(safe_path / "dest")})
            resp = await client.patch(f"libraries/{main['id']}", json={"organize_target_path": cleared})
            assert resp.status_code == 200, resp.text
            assert (resp.json()["organize_target_id"], resp.json()["organize_target_path"]) == (None, None)
        assert len((await client.get("libraries")).json()["items"]) == 2

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_uses_updated_series_kind_for_layout(self, client: AsyncClient, safe_path: Path) -> None:
        main = await self._create(client, safe_path / "main", video_template="{series}/{number}.{ext}")
        resp = await client.patch(
            f"libraries/{main['id']}",
            json={
                "series_kind": "series",
                "organize_target_path": str(safe_path / "o"),
                "misfit_target_path": str(safe_path / "m"),
            },
        )
        assert resp.status_code == 200, resp.text
        libs = {lib["id"]: lib for lib in (await client.get("libraries")).json()["items"]}
        assert libs[resp.json()["organize_target_id"]]["video_template"] == "{series}/{number}.{ext}"
        assert libs[resp.json()["misfit_target_id"]]["video_template"] == "{number}.{ext}"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejections_leave_no_trace(self, client: AsyncClient, safe_path: Path, tmp_path: Path) -> None:
        other = await self._create(client, safe_path / "other")
        main_dir = safe_path / "main"
        main_dir.mkdir()
        outside = tmp_path / "outside" / "dest"
        cases: list[tuple[dict[str, object], str]] = [
            ({"organize_target_path": str(outside)}, "安全目录"),
            ({"organize_target_path": str(safe_path / "n"), "organize_target_id": other["id"]}, "不能同时"),
            ({"misfit_target_path": str(safe_path / "n"), "misfit_target_id": other["id"]}, "不能同时"),
            ({"misfit_target_path": str(safe_path / "n")}, "不能设置「纠错到」"),
            ({"organize_target_path": str(main_dir / "inside")}, "互相嵌套"),
            ({"organize_target_path": str(safe_path)}, "互相嵌套"),
            ({"organize_target_path": str(safe_path / "n"), "move_mode": "copy"}, "必须是「移动」"),
            ({"organize_target_path": str(other["path"]) + "/../other/../../.."}, "安全目录"),
        ]
        for extra, detail in cases:
            resp = await client.post("libraries", json={"path": str(main_dir), "scan": False, **extra})
            assert resp.status_code == 422, (extra, resp.text)
            assert detail in resp.text, (extra, resp.text)
        file_path = safe_path / "a-file"
        file_path.write_text("x")
        resp = await client.post(
            "libraries", json={"path": str(main_dir), "scan": False, "organize_target_path": str(file_path)}
        )
        assert resp.status_code == 422
        # 失败的请求既不留库也不留目录.
        assert [lib["id"] for lib in (await client.get("libraries")).json()["items"]] == [other["id"]]
        assert not (safe_path / "n").exists()
        assert not outside.exists()

        main = await self._create(client, main_dir)
        resp = await client.patch(
            f"libraries/{main['id']}",
            json={"organize_target_path": str(safe_path / "n"), "organize_target_id": other["id"]},
        )
        assert resp.status_code == 422
        resp = await client.patch(f"libraries/{main['id']}", json={"organize_target_path": str(main_dir)})
        assert resp.status_code == 422
        assert "不能是本库自己" in resp.text
        assert len((await client.get("libraries")).json()["items"]) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_copy_resources_default_excludes_trailer(client: AsyncClient, repo: Repository, safe_path: Path):
    target = safe_path / "defaults"
    target.mkdir()
    created = await client.post("libraries", json={"path": str(target), "scan": False})
    assert created.status_code == 201
    assert set(created.json()["copy_resources"]) == {"thumb", "poster", "extrafanart"}
    via_repo = await repo.create_library(name="r", path=str(safe_path))
    assert set(via_repo.copy_resources) == {"thumb", "poster", "extrafanart"}


class TestScanOnlyDuplicateAlerts:
    """只扫描库的同番号告警随库的删除与去向配置变化而清掉."""

    @staticmethod
    async def _create(client: AsyncClient, path: Path, **extra: object) -> dict[str, object]:
        path.mkdir(parents=True, exist_ok=True)
        resp = await client.post("libraries", json={"path": str(path), "scan": False, **extra})
        assert resp.status_code == 201, resp.text
        return resp.json()

    @staticmethod
    def _raise(app: FastAPI, library_id: object) -> str:
        key = f"{SCAN_ONLY_DUPLICATES_ALERT}:{library_id}"
        app.state.runtime.alerts.raise_alert(
            key, SCAN_ONLY_DUPLICATES_ALERT, "warning", library="x", count="1", detail="d"
        )
        return key

    @pytest.mark.asyncio(loop_scope="function")
    async def test_delete_library_clears_alert(
        self, client: AsyncClient, app: FastAPI, safe_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """删库立即清掉它自己的告警, 别的库的交给后台重算 (这里换成假的: 手挂的告警没有真实重复, 真重算会清掉它)."""
        lib = await self._create(client, safe_path / "scan")
        other = await self._create(client, safe_path / "other")
        await self._drain()  # 启动时的全量重算先跑完, 同样会清掉手挂的告警
        recomputed: list[object] = []

        async def spy(*args: object, **_: object) -> int:
            recomputed.append(args)
            return 0

        monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", spy)
        key, other_key = self._raise(app, lib["id"]), self._raise(app, other["id"])

        assert (await client.delete(f"libraries/{lib['id']}")).status_code == 200
        await self._drain()

        keys = {a.key for a in app.state.runtime.alerts.items()}
        assert key not in keys
        assert other_key in keys
        assert len(recomputed) == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_library_with_target_clears_alert(
        self, client: AsyncClient, app: FastAPI, safe_path: Path
    ) -> None:
        lib = await self._create(client, safe_path / "scan")
        key = self._raise(app, lib["id"])

        resp = await client.patch(f"libraries/{lib['id']}", json={"organize_target_path": str(safe_path / "dest")})

        assert resp.status_code == 200, resp.text
        await self._drain()
        assert key not in {a.key for a in app.state.runtime.alerts.items()}

    @staticmethod
    async def _seed(app: FastAPI, lib: dict[str, object], root: Path, *names: str) -> None:
        """在库目录里放真实文件并登记库内索引 (文件名即番号来源)."""
        repo: Repository = app.state.runtime.repo
        for name in names:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"video")
            await repo.create_media_file(int(str(lib["id"])), path=str(path), size=5)

    @staticmethod
    async def _drain() -> None:
        """等后台重算跑完."""
        await asyncio.gather(*scan_duplicates._background)

    @staticmethod
    def _alerts(app: FastAPI) -> dict[str, dict[str, str]]:
        return {a.key: dict(a.params) for a in app.state.runtime.alerts.items() if a.code == SCAN_ONLY_DUPLICATES_ALERT}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_delete_library_refreshes_other_alerts(self, client: AsyncClient, app: FastAPI, safe_path: Path):
        """A、B 同番号: 删掉 B 后 A 的告警随之消失 (不再列着 B 的文件)."""
        a = await self._create(client, safe_path / "a")
        b = await self._create(client, safe_path / "b")
        await self._seed(app, a, safe_path / "a", "AIAV-001.mp4")
        await self._seed(app, b, safe_path / "b", "AIAV-001.mkv")
        repo, alerts = app.state.runtime.repo, app.state.runtime.alerts
        await refresh_scan_only_alerts(repo, alerts)
        assert set(self._alerts(app)) == {
            f"{SCAN_ONLY_DUPLICATES_ALERT}:{a['id']}",
            f"{SCAN_ONLY_DUPLICATES_ALERT}:{b['id']}",
        }

        assert (await client.delete(f"libraries/{b['id']}")).status_code == 200
        await self._drain()

        assert self._alerts(app) == {}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_delete_target_library_makes_source_scan_only(
        self, client: AsyncClient, app: FastAPI, safe_path: Path
    ):
        """删掉去向库 T: 指向它的来源库 S 变成只扫描库, 它的同番号提醒随之出现."""
        target = await self._create(client, safe_path / "t")
        source = await self._create(client, safe_path / "s", organize_target_id=target["id"])
        await self._seed(app, source, safe_path / "s", "a/AIAV-001.mp4", "b/AIAV-001 2.mp4")
        await refresh_scan_only_alerts(app.state.runtime.repo, app.state.runtime.alerts)
        assert self._alerts(app) == {}  # S 配了去向, 由整理阶段查重

        assert (await client.delete(f"libraries/{target['id']}")).status_code == 200
        await self._drain()

        assert list(self._alerts(app)) == [f"{SCAN_ONLY_DUPLICATES_ALERT}:{source['id']}"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rename_updates_library_name_in_other_alerts(
        self, client: AsyncClient, app: FastAPI, safe_path: Path
    ):
        a = await self._create(client, safe_path / "a", name="甲库")
        b = await self._create(client, safe_path / "b", name="乙库")
        await self._seed(app, a, safe_path / "a", "AIAV-001.mp4")
        await self._seed(app, b, safe_path / "b", "AIAV-001.mkv")
        await refresh_scan_only_alerts(app.state.runtime.repo, app.state.runtime.alerts)
        assert "乙库" in self._alerts(app)[f"{SCAN_ONLY_DUPLICATES_ALERT}:{a['id']}"]["detail"]

        assert (await client.patch(f"libraries/{b['id']}", json={"name": "丙库"})).status_code == 200
        await self._drain()

        detail = self._alerts(app)[f"{SCAN_ONLY_DUPLICATES_ALERT}:{a['id']}"]["detail"]
        assert "丙库" in detail and "乙库" not in detail

    @pytest.mark.asyncio(loop_scope="function")
    async def test_patch_does_not_wait_for_slow_disk(
        self, client: AsyncClient, app: FastAPI, safe_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """读盘卡住 (NAS 离线) 时 PATCH 照常返回; 重算在后台, 超时后放弃."""
        lib = await self._create(client, safe_path / "scan")

        async def hang(*_: object, **__: object) -> int:
            await asyncio.sleep(3600)
            return 0

        monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", hang)
        monkeypatch.setattr(scan_duplicates, "SCAN_ALERT_REBUILD_TIMEOUT", 0.05)

        resp = await asyncio.wait_for(client.patch(f"libraries/{lib['id']}", json={"name": "新名"}), 5)

        assert resp.status_code == 200
        await asyncio.wait_for(self._drain(), 5)  # 限时到了, 后台任务自己结束

    @pytest.mark.asyncio(loop_scope="function")
    async def test_patch_of_unrelated_field_does_not_recompute(
        self, client: AsyncClient, app: FastAPI, safe_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        lib = await self._create(client, safe_path / "scan")
        calls: list[object] = []

        async def spy(*args: object, **_: object) -> int:
            calls.append(args)
            return 0

        monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", spy)

        assert (await client.patch(f"libraries/{lib['id']}", json={"write_nfo": False})).status_code == 200
        await self._drain()
        assert calls == []

        # 前端每次保存都发整张表单: 带着没变的库名、去向、自动整理也不重算.
        unchanged = {
            "name": lib["name"],
            "auto_organize": False,
            "organize_target_id": None,
            "misfit_target_id": None,
            "write_nfo": True,
        }
        assert (await client.patch(f"libraries/{lib['id']}", json=unchanged)).status_code == 200
        await self._drain()
        assert calls == []

        assert (await client.patch(f"libraries/{lib['id']}", json={"auto_organize": True})).status_code == 200
        await self._drain()
        assert len(calls) == 1


class TestExtraPaths:
    """(fork) 一个库多个文件夹."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_create_patch_and_reject(self, client: AsyncClient, safe_path: Path, tmp_path: Path) -> None:
        main, extra = safe_path / "main", safe_path / "extra"
        main.mkdir()
        extra.mkdir()
        created = await client.post(
            "libraries", json={"path": str(main), "extra_paths": [str(extra), ""], "scan": False}
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["extra_paths"] == [str(extra)]
        lib_id = body["id"]

        outside = tmp_path / "outside"
        outside.mkdir()
        rejected = await client.patch(f"libraries/{lib_id}", json={"extra_paths": [str(outside)]})
        assert rejected.status_code in (403, 422)
        nested = await client.patch(f"libraries/{lib_id}", json={"extra_paths": [str(main)]})
        assert nested.status_code == 200 and nested.json()["extra_paths"] == []
        (main / "inner").mkdir()
        inner = await client.patch(f"libraries/{lib_id}", json={"extra_paths": [str(main / "inner")]})
        assert inner.status_code == 422 and "嵌套" in inner.json()["detail"]
        assert (await client.get(f"libraries/{lib_id}")).json()["extra_paths"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_refused_while_organize_is_pending(
    client: AsyncClient, repo: Repository, safe_path: Path, stop_worker: None, monkeypatch: pytest.MonkeyPatch
):
    """(fork) 本库或以它为去向的库有整理任务时不删; 预查之后才排上的也由删除事务挡住."""
    ids = []
    for name in ("target", "source"):
        (safe_path / name).mkdir()
        created = await client.post("libraries", json={"path": str(safe_path / name), "scan": False})
        ids.append(created.json()["id"])
    target, source = ids
    changed = await client.patch(f"libraries/{source}", json={"organize_target_id": target})
    assert changed.status_code == 200, changed.text

    queued = await repo.create_task(TaskType.ORGANIZE, {"library_id": target})
    assert (await client.delete(f"libraries/{target}")).status_code == 409
    assert queued.id is not None and await repo.delete_task(queued.id)

    original = repo.library_delete_blockers

    async def late(library_id: int):
        found = await original(library_id)
        await repo.create_task(TaskType.ORGANIZE, {"library_id": source})
        return found

    monkeypatch.setattr(repo, "library_delete_blockers", late)
    assert (await client.delete(f"libraries/{target}")).status_code == 409
    assert await repo.get_library(target) is not None
