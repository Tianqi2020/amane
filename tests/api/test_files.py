"""/files 端点测试 - 文件浏览器"""

import asyncio
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.api.routes import files as files_route
from amane.concurrency import detached
from tests.helpers import LoopProgressProbe

if TYPE_CHECKING:
    from httpx2 import AsyncClient


def _canonical_path(p: Path) -> str:
    """/files 回传的规范路径形态 (routes/files.py:_canonical_response_path).

    as_posix + 去 ``\\?\\`` 设备前缀; Windows 下与 ``str(Path)`` (原生 ``\\``) 不同.
    """
    s = str(p.resolve().as_posix())
    if s.startswith("//?/UNC/"):
        return "//" + s[len("//?/UNC/") :]
    if s.startswith("//?/"):
        return s[len("//?/") :]
    return s


class TestListFiles:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_directory(self, client: AsyncClient, safe_path):
        (safe_path / "z_dir").mkdir()
        (safe_path / "a_file.txt").write_text("x")
        (safe_path / "data.bin").write_bytes(b"\x00" * 100)
        (safe_path / ".hidden").write_text("secret")
        listed_file = safe_path / "somefile.txt"
        listed_file.write_text("content")

        resp = await client.get("files", params={"path": str(safe_path)})
        assert resp.status_code == 200
        body = resp.json()
        assert body["path"] == _canonical_path(safe_path)
        items = body["items"]
        names = {e["name"] for e in items}
        assert names == {"z_dir", "a_file.txt", "data.bin", "somefile.txt"}
        assert items[0]["type"] == "directory"

        file_entry = next(e for e in items if e["name"] == "data.bin")
        assert file_entry["size"] == 100
        dir_entry = next(e for e in items if e["name"] == "z_dir")
        assert dir_entry["size"] is None

        shown = await client.get("files", params={"path": str(safe_path), "show_hidden": True})
        assert ".hidden" in {e["name"] for e in shown.json()["items"]}

        parent = await client.get("files", params={"path": str(listed_file)})
        assert parent.status_code == 200
        assert "somefile.txt" in {e["name"] for e in parent.json()["items"]}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_relative_path_returns_canonical_absolute(self, client: AsyncClient, safe_path):
        """相对输入 (首次起点 ".") 响应回传 resolve 后的规范绝对路径."""
        resp = await client.get("files", params={"path": "."})
        assert resp.status_code == 200
        assert resp.json()["path"] == _canonical_path(safe_path)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_relative_path_with_base(self, client: AsyncClient, safe_path):
        """相对输入以 base (当前浏览目录) 为基准, 回传规范绝对路径."""
        target = safe_path / "sub"
        target.mkdir()
        resp = await client.get("files", params={"path": "sub", "base": str(safe_path)})
        assert resp.status_code == 200
        assert resp.json()["path"] == _canonical_path(target)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_relative_path_escapes_base_rejected(self, client: AsyncClient, safe_path):
        """相对输入经 base 越界 ("..") 与绝对路径同一安全边界 → 403."""
        resp = await client.get("files", params={"path": "..", "base": str(safe_path)})
        assert resp.status_code == 403

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_rejects_illegal_paths(self, client: AsyncClient, safe_path, tmp_path):
        outside = await client.get("files", params={"path": str(tmp_path)})
        assert outside.status_code == 403
        missing = await client.get("files", params={"path": str(safe_path / "nope")})
        assert missing.status_code == 404

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_virtual_volume_literal_resolution(self, client: AsyncClient, safe_path, monkeypatch):
        """虚拟挂载盘 (CloudDrive2 类) 无法规范化查询、只返回字面路径时仍可浏览 (issue #8)."""
        (safe_path / "movies").mkdir()

        def fake_realpath(path, *, strict=False):
            # 模拟此类卷的容错结果: 只给出输入的字面绝对路径
            return os.path.abspath(os.fspath(path))  # noqa: PTH100

        monkeypatch.setattr(os.path, "realpath", fake_realpath)
        resp = await client.get("files", params={"path": str(safe_path / "movies")})
        assert resp.status_code == 200
        body = resp.json()
        assert body["path"] == _canonical_path(safe_path / "movies")
        assert body["items"] == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_scandir_oserror_maps_to_500(self, client: AsyncClient, safe_path, monkeypatch):
        """网络盘挂载失效 (macOS errno 6) 等 OSError 不再是裸 500 无日志."""

        def fake_scandir(path):
            raise OSError(6, "Device not configured")

        monkeypatch.setattr("amane.api.routes.files.os.scandir", fake_scandir)
        resp = await client.get("files", params={"path": str(safe_path)})
        assert resp.status_code == 500
        detail = resp.json()["detail"]
        assert "Device not configured" in detail

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_scandir_does_not_block_event_loop(self, client: AsyncClient, safe_path, monkeypatch):
        """scandir 在线程池: FUSE 上的慢目录不能阻塞同循环上的其它 coroutine."""
        real_scandir = os.scandir
        probe = LoopProgressProbe()

        def slow_scandir(path):
            probe.wait()
            return real_scandir(path)

        monkeypatch.setattr("amane.api.routes.files.os.scandir", slow_scandir)

        listed, _ = await asyncio.gather(client.get("files", params={"path": str(safe_path)}), probe.marker())
        assert listed.status_code == 200
        assert probe.passed, "scandir 不在线程池: 事件循环已在整个目录枚举期间被独占"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_entry_stat_error_skips_metadata(self, client: AsyncClient, safe_path, monkeypatch):
        """单个条目 stat 失败只丢该条元数据, 不影响整体列表 (网络盘瞬断场景)."""

        class FakeEntry:
            def __init__(self, name: str, path: Path) -> None:
                self.name = name
                self.path = str(path)

            def stat(self):
                raise OSError(5, "Input/output error")

        fake = FakeEntry("gone.txt", safe_path / "gone.txt")

        def fake_scandir(path):
            return iter([fake])

        monkeypatch.setattr("amane.api.routes.files.os.scandir", fake_scandir)
        resp = await client.get("files", params={"path": str(safe_path)})
        assert resp.status_code == 200
        assert resp.json()["items"] == [
            {
                "name": "gone.txt",
                "path": _canonical_path(safe_path / "gone.txt"),
                "type": "file",
                "size": None,
                "last_modified": None,
            }
        ]


class TestListFilesAllowAll:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_lists_path_outside_files_dir(self, allow_all_client: AsyncClient, tmp_path: Path):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (outside / "movie").mkdir()
        resp = await allow_all_client.get("files", params={"path": str(outside)})
        assert resp.status_code == 200
        assert resp.json()["path"] == _canonical_path(outside)
        assert "movie" in {e["name"] for e in resp.json()["items"]}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_relative_parent_not_forbidden(self, allow_all_client: AsyncClient, tmp_path: Path):
        nested = tmp_path / "elsewhere" / "nested"
        nested.mkdir(parents=True)
        resp = await allow_all_client.get("files", params={"path": "..", "base": str(nested)})
        assert resp.status_code == 200
        assert resp.json()["path"] == _canonical_path(nested.parent)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_missing_still_404(self, allow_all_client: AsyncClient, tmp_path: Path):
        resp = await allow_all_client.get("files", params={"path": str(tmp_path / "nope")})
        assert resp.status_code == 404


class TestListRoots:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_roots_list_drives_and_allowed_dirs(self, client: AsyncClient, safe_path):
        """(fork) 左栏: 盘符全部列出; 放行的文件夹单列; 盘符根不在放行范围内时标为不可浏览."""
        resp = await client.get("files/roots")
        assert resp.status_code == 200
        body = resp.json()
        assert body["drives"], "至少有一个盘符 (POSIX 为 /)"
        assert all({"path", "label", "kind", "allowed"} <= set(d) for d in body["drives"])
        allowed = body["allowed_dirs"]
        assert allowed is not None
        assert _canonical_path(safe_path) in {d["path"] for d in allowed}
        anchor = Path(safe_path.resolve().anchor).as_posix()
        own_drive = next(d for d in body["drives"] if d["path"].lower() == anchor.lower())
        assert own_drive["allowed"] is False

        # 盘符根在左栏可点, 但浏览仍受安全目录约束 (与 /files 同口径).
        denied = await client.get("files", params={"path": own_drive["path"]})
        assert denied.status_code == 403


@pytest.mark.parametrize(
    ("safe", "allowed"),
    [
        ([], False),
        (["Z:/"], True),
        (["//nas/share"], True),  # 启动时映射盘解析成 UNC
        (["//nas/share/media"], False),
        (["//nas/other"], False),
        (["Z:/media"], False),
    ],
)
def test_network_drive_roots_are_compared_without_touching_the_share(
    monkeypatch: pytest.MonkeyPatch, safe: list[str], allowed: bool
) -> None:
    """(fork, Q606) 列盘符是读请求, 不能解析网络盘."""
    if os.name != "nt":
        pytest.skip("盘符与 UNC 只有 Windows")
    touched: list[str] = []
    real = os.path.realpath

    def realpath(path: str, **kwargs: bool) -> str:
        touched.append(os.fspath(path))
        return real(path, **kwargs)

    def resolve(self: Path, strict: bool = False) -> Path:
        touched.append(str(self))
        return self

    monkeypatch.setattr(os.path, "realpath", realpath)
    monkeypatch.setattr(Path, "resolve", resolve)
    monkeypatch.setattr(files_route, "_drive_roots", lambda: [("Z:\\", "network", "\\\\nas\\share")])
    body = asyncio.run(files_route._list_roots_sync([Path(p) for p in safe]))
    assert [d.allowed for d in body.drives] == [allowed]
    # 放行目录就是盘根 (两种写法) 时不再单列
    assert len(body.allowed_dirs or []) == (0 if safe in (["Z:/"], ["//nas/share"]) else len(safe))
    assert touched == []


@pytest.mark.asyncio(loop_scope="function")
async def test_unresponsive_disk_gives_up(client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch):
    """(fork) 网络盘没有响应: 到时限回 503, 不一直占着线程池."""
    release = threading.Event()
    monkeypatch.setattr(files_route, "_list_files_sync", lambda *_, **__: release.wait(30))
    monkeypatch.setattr(detached, "_THERE_S", 0.2)
    monkeypatch.setattr(detached, "_ABANDONED", {})
    monkeypatch.setattr(detached, "_HELD_OFF", {})
    try:
        resp = await client.get("files", params={"path": str(safe_path)})
    finally:
        release.set()
    assert resp.status_code == 503


class TestUncRejectedBeforeResolve:
    """(fork) UNC 路径在碰文件系统之前按字面判: 外站图片标签发来的 GET 不能让本机去连别的主机的 SMB."""

    _FORMS = (r"\\evil.example\share\x", "//evil.example/share/x", r"\\?\UNC\evil.example\share\x")

    @staticmethod
    def _count_resolve(monkeypatch: pytest.MonkeyPatch) -> list[str]:
        calls: list[str] = []

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            calls.append(str(self))
            raise OSError("stop before touching the network")

        monkeypatch.setattr(Path, "resolve", fake_resolve)
        return calls

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("raw", _FORMS)
    async def test_outside_safe_dirs_refused_without_resolve(
        self, raw: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from fastapi import HTTPException

        from amane.api.routes.files import _list_files_sync

        calls = self._count_resolve(monkeypatch)
        for path, base in ((raw, None), ("sub", raw)):
            with pytest.raises(HTTPException) as exc:
                _list_files_sync(path, base, False, [tmp_path])
            assert exc.value.status_code == 403
        assert calls == []

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("safe_dirs", [[Path("//nas/share")], None], ids=["under-unc-safe-dir", "allow-all"])
    async def test_allowed_unc_goes_on_to_resolve(self, safe_dirs: list[Path] | None, monkeypatch: pytest.MonkeyPatch):
        """字面上就在安全目录里的 UNC (映射盘解析出来的安全目录就是这种), 以及不设边界时, 照旧往下走."""
        from fastapi import HTTPException

        from amane.api.routes.files import _list_files_sync

        calls = self._count_resolve(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            _list_files_sync("//nas/share/movies", None, False, safe_dirs)
        assert exc.value.status_code == 400  # 走到了 resolve (被假的 resolve 拦下)
        assert len(calls) == 1

    @pytest.mark.skipif(os.name != "nt", reason="realpath / _getfinalpathname 是 Windows 上真正连网的两步")
    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("raw", _FORMS)
    async def test_windows_never_reaches_realpath(self, raw: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        import nt  # pyright: ignore[reportMissingImports]

        from fastapi import HTTPException

        from amane.api.routes.files import _list_files_sync

        calls: list[str] = []
        real_realpath, real_final = os.path.realpath, nt._getfinalpathname  # pyright: ignore[reportAttributeAccessIssue]

        def count_realpath(p, *a, **k):
            calls.append(f"realpath:{p}")
            return real_realpath(p, *a, **k)

        def count_final(p):
            calls.append(f"final:{p}")
            return real_final(p)

        monkeypatch.setattr(os.path, "realpath", count_realpath)
        monkeypatch.setattr(nt, "_getfinalpathname", count_final)
        with pytest.raises(HTTPException) as exc:
            _list_files_sync(raw, None, False, [tmp_path])
        assert exc.value.status_code == 403
        assert calls == []


class TestFilesSourceCheck:
    """(fork) 文件浏览接口不论什么方法都查来源; 脚本不带这些头照常放行."""

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("headers", "expected"),
        [
            ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"}, 403),
            ({"Origin": "https://evil.example"}, 403),
            ({"Sec-Fetch-Site": "same-origin"}, 200),
            ({}, 200),
        ],
    )
    async def test_list_and_roots(
        self, allow_all_client: AsyncClient, tmp_path: Path, headers: dict[str, str], expected: int
    ):
        resp = await allow_all_client.get("files", params={"path": str(tmp_path)}, headers=headers)
        assert resp.status_code == expected
        resp = await allow_all_client.get("files/roots", headers=headers)
        assert resp.status_code == expected

    @pytest.mark.asyncio(loop_scope="function")
    async def test_cross_site_unc_refused_before_resolve(
        self, allow_all_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        calls = TestUncRejectedBeforeResolve._count_resolve(monkeypatch)
        resp = await allow_all_client.get(
            "files", params={"path": "//evil.example/share"}, headers={"Sec-Fetch-Site": "cross-site"}
        )
        assert resp.status_code == 403
        assert calls == []


@pytest.mark.asyncio(loop_scope="function")
async def test_allow_all_unc_refused_for_navigation(allow_all_client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    """(fork) 不设边界时, 在别的程序里点开的链接 (Sec-Fetch-Site: none) 指向 UNC 也拒, 不解析."""
    calls = TestUncRejectedBeforeResolve._count_resolve(monkeypatch)
    resp = await allow_all_client.get(
        "files", params={"path": "//evil.example/share"}, headers={"Sec-Fetch-Site": "none"}
    )
    assert resp.status_code == 403
    assert calls == []
