"""由本程序下载的程序: 核对过才用, 各版本分开放, 选用哪个版本."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

from amane.dependencies.fetch import FetchError, WebFetch
from amane.dependencies.programs import (
    ProgramError,
    Release,
    ensure_program,
    install,
    is_newer,
    sweep_leftovers,
    tools_dir,
)
from amane.dependencies.records import Choice, RecordBook, read_records
from amane.net.mihomo_program import MIHOMO
from tests.dependencies.fakes import PINNED, PROGRAM, Site, sha, tool, zipped

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from amane.dependencies.programs import GithubProgram

EXE = tool().executable


@pytest.mark.parametrize(
    ("content", "asset", "files"),
    [
        pytest.param(PINNED, {}, [EXE], id="gz"),
        pytest.param(zipped({"dir/tool-x.exe": PROGRAM, "readme.txt": b""}), {}, [EXE], id="zip 里唯一的程序"),
        pytest.param(
            zipped({"a/bin/tool.exe": PROGRAM, "a/bin/probe.exe": b"p", "a/doc.txt": b""}),
            {"files": {EXE: "*/bin/tool.exe", "probe.exe": "*/bin/probe.exe"}},
            sorted([EXE, "probe.exe"]),
            id="zip 里挑几个",
        ),
        pytest.param(
            zipped({f"top/{EXE}": PROGRAM, "top/top/model.bin": b"m"}),
            {"whole": True},
            sorted([EXE, "top"]),
            id="整个 zip, 去掉顶层",
        ),
        pytest.param(
            zipped({EXE: PROGRAM, "lib/a.dll": b"d"}), {"whole": True}, sorted([EXE, "lib"]), id="整个 zip, 没有顶层"
        ),
    ],
)
@pytest.mark.asyncio
async def test_downloaded_once_even_when_asked_twice_at_the_same_time(
    tmp_path: Path, content: bytes, asset: Mapping[str, Any], files: list[str]
) -> None:
    program, site = tool(content, **asset), Site(files={"tool-1.0.0.pkg": content})
    first, second = await asyncio.gather(*(ensure_program(program, tmp_path, site) for _ in range(2)))
    assert first == second == program.path(tmp_path, "1.0.0") and first.read_bytes() == PROGRAM
    assert sys.platform == "win32" or os.access(first, os.X_OK)
    assert site.asked == ["https://github.com/maker/tool/releases/download/v1.0.0/tool-1.0.0.pkg"]
    assert sorted(path.name for path in first.parent.iterdir()) == files
    assert [path.name for path in first.parent.parent.iterdir()] == ["1.0.0"]


TWO = zipped({"a.exe": b"", "b.exe": b""})
OUTSIDE = zipped({"../evil.txt": b"x", "other.txt": b""})


@pytest.mark.parametrize(
    ("program", "content", "says"),
    [
        pytest.param(tool(checked=b"other"), PINNED, "校验值不一致", id="内容被改过"),
        pytest.param(tool(), None, "下载 tool 1.0.0 失败 .*github.com", id="连不上"),
        pytest.param(tool(b"<html>"), b"<html>", "压缩包打不开", id="不是压缩包"),
        pytest.param(tool(TWO), TWO, "压缩包打不开", id="包里不止一个程序"),
        pytest.param(tool(TWO, whole=True), TWO, "压缩包打不开", id="整个包里没有程序"),
        pytest.param(tool(OUTSIDE, whole=True), OUTSIDE, "压缩包打不开", id="包里的路径往外指"),
        pytest.param(tool(PINNED[:-9]), PINNED[:-9], "压缩包打不开", id="压缩包不完整"),
        pytest.param(tool(version=""), PINNED, "没有项目固定的版本", id="没有固定版本"),
    ],
)
@pytest.mark.asyncio
async def test_nothing_is_left_behind_when_it_cannot_be_used(
    tmp_path: Path, program: GithubProgram, content: bytes | None, says: str
) -> None:
    site = Site(files={"tool-1.0.0.pkg": content} if content is not None else {})
    with pytest.raises(ProgramError, match=says):
        await ensure_program(program, tmp_path, site)
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]
    assert not (tmp_path.parent / "evil.txt").exists()


@pytest.mark.asyncio
async def test_folder_that_cannot_be_written(tmp_path: Path) -> None:
    (tmp_path / "tools").touch()  # 同名的文件占着位置
    with pytest.raises(ProgramError, match="放不进数据文件夹"):
        await ensure_program(tool(), tmp_path, Site(files={"tool": PINNED}))


@pytest.mark.asyncio
async def test_unsupported_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.machine", lambda: "mips")
    assert not MIHOMO.supported
    with pytest.raises(ProgramError, match=r"没有适合这台机器的版本: .* mips"):
        await ensure_program(tool(), tmp_path, Site())


@pytest.mark.parametrize(
    ("pinned", "chosen", "installed", "used"),
    [
        pytest.param("1.0.0", "1.2.0", True, "1.2.0", id="用更新到的版本"),
        pytest.param("1.0.0", "1.2.0", False, "1.0.0", id="更新到的版本被删了"),
        pytest.param("1.10.0", "1.9.0", True, "1.10.0", id="项目固定的版本更新"),
        pytest.param("1.0.0", "1.0.0", True, "1.0.0", id="一样新"),
        pytest.param("1.0.0", "乱写", True, "1.0.0", id="认不出的版本号"),
        pytest.param("1.0.0", None, False, "1.0.0", id="没有更新过"),
    ],
)
@pytest.mark.asyncio
async def test_which_version_is_used(
    tmp_path: Path, pinned: str, chosen: str | None, installed: bool, used: str
) -> None:
    program, site = tool(version=pinned), Site(files={"tool": PINNED})
    if chosen is not None and installed:
        await install(program, Release(chosen, "https://site.example/tool", sha(PINNED)), tmp_path, site)
    await asyncio.to_thread(RecordBook(tmp_path).choose, "tool", Choice(version=chosen))
    assert await ensure_program(program, tmp_path, site) == program.path(tmp_path, used)


@pytest.mark.parametrize("content", [b"", b"{", b'{"choices": 1}'])
def test_unreadable_records_fall_back_to_the_pinned_version(tmp_path: Path, content: bytes) -> None:
    RecordBook(tmp_path).choose("tool", Choice(version="2"))
    path = tmp_path / "tools" / "versions.json"
    assert path.is_file()
    path.write_bytes(content)
    assert read_records(tmp_path).choices == {}


@pytest.mark.parametrize(
    ("candidate", "current", "newer"),
    [
        ("1.19.35", "1.9.40", True),
        ("20250915", "20250915", False),
        ("7.3", "7.23", False),
        ("x", "1", False),
        ("1", "", False),
    ],
)
def test_is_newer(candidate: str, current: str, newer: bool) -> None:
    assert is_newer(candidate, current) is newer


def test_mihomo_packages_point_at_the_pinned_version() -> None:
    for (system, _), asset in MIHOMO.assets.items():
        assert re.fullmatch(r"[0-9a-f]{64}", asset.sha256)
        assert asset.name.endswith(f"-v{{version}}.{'zip' if system == 'win32' else 'gz'}")
    assert len({asset.sha256 for asset in MIHOMO.assets.values()}) == len(MIHOMO.assets)


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        """与 GitHub API 一样, 不带 User-Agent 的请求回 403."""
        found = bool(self.headers["User-Agent"]) and self.path == "/file"
        self.send_response(200 if found else 404 if self.headers["User-Agent"] else 403)
        self.send_header("Content-Length", str(len(PROGRAM) if found else 0))
        self.end_headers()
        if found:
            self.wfile.write(PROGRAM)

    def log_message(self, format: str, *args: object) -> None:
        return


@contextmanager
def _site() -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), _Page) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


@pytest.mark.asyncio
async def test_web_fetch_goes_direct_when_the_proxy_does_not_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    seen: list[tuple[int, int | None]] = []
    with _site() as site:
        fetch = WebFetch(lambda: "http://127.0.0.1:1")
        assert await fetch.text(f"{site}/file") == PROGRAM.decode()
        target = tmp_path / "file"
        assert await fetch.file(f"{site}/file", target, lambda *step: seen.append(step)) == sha(PROGRAM)
        assert target.read_bytes() == PROGRAM and seen[-1] == (len(PROGRAM), len(PROGRAM))
        with pytest.raises(FetchError, match="HTTP 404"):
            await fetch.text(f"{site}/missing")


@pytest.mark.asyncio
async def test_half_finished_downloads_are_swept(tmp_path: Path) -> None:
    """(fork, Q616) 强杀留下的 .download / .partial 清掉并报出版本; 装好的版本不动."""
    program = tool()
    root = tools_dir(tmp_path) / program.name
    (root / "2.0.0.partial").mkdir(parents=True)
    (root / "2.0.0.download").write_bytes(b"half")
    (root / "1.0.0").mkdir()
    (root / "1.0.0" / EXE).write_bytes(PROGRAM)
    assert await sweep_leftovers(program, tmp_path) == ["2.0.0"]
    assert [entry.name for entry in root.iterdir()] == ["1.0.0"]
    assert await sweep_leftovers(program, tmp_path) == []
