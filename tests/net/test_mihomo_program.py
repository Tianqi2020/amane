"""mihomo 程序: 首次使用时下载, 核对过才用."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import os
import re
import sys
import zipfile
from typing import TYPE_CHECKING

import pytest
from curl_cffi.requests.exceptions import ConnectionError as Unreachable

from amane.net.mihomo_line import LineError
from amane.net.mihomo_program import PACKAGES, VERSION, Package, ensure_mihomo, program_path

if TYPE_CHECKING:
    from pathlib import Path

PROGRAM = b"mihomo program"


def _zip(*names: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, PROGRAM)
    return buffer.getvalue()


def _package(content: bytes) -> Package:
    return Package("test", hashlib.sha256(content).hexdigest())


class Site:
    def __init__(self, content: bytes, *, broken: tuple[str | None, ...] = ()) -> None:
        self.content = content
        self.broken = broken
        self.asked: list[str | None] = []

    async def fetch(self, _url: str, proxy: str | None) -> bytes:
        self.asked.append(proxy)
        await asyncio.sleep(0)
        if proxy in self.broken:
            raise Unreachable("https://site.example refused")
        return self.content


@pytest.mark.parametrize(
    "content", [pytest.param(gzip.compress(PROGRAM), id="gz"), pytest.param(_zip("mihomo-x.exe"), id="zip")]
)
@pytest.mark.asyncio
async def test_downloaded_once_even_when_asked_twice_at_the_same_time(tmp_path: Path, content: bytes) -> None:
    site = Site(content)
    package = _package(content)
    first, second = await asyncio.gather(
        *(ensure_mihomo(tmp_path, "http://proxy.example", package=package, fetch=site.fetch) for _ in range(2))
    )
    assert first == second == program_path(tmp_path) and first.read_bytes() == PROGRAM
    assert sys.platform == "win32" or os.access(first, os.X_OK)
    assert site.asked == ["http://proxy.example"]
    assert [path.name for path in first.parent.iterdir()] == [first.name]


@pytest.mark.asyncio
async def test_goes_direct_when_the_proxy_does_not_work(tmp_path: Path) -> None:
    content = gzip.compress(PROGRAM)
    site = Site(content, broken=("http://proxy.example",))
    await ensure_mihomo(tmp_path, "http://proxy.example", package=_package(content), fetch=site.fetch)
    assert site.asked == ["http://proxy.example", None]


@pytest.mark.parametrize(
    ("content", "checked", "broken", "says"),
    [
        pytest.param(gzip.compress(PROGRAM), b"other", (), "校验值不一致", id="内容被改过"),
        pytest.param(b"", b"", (None,), "下载 mihomo .* 失败 .*github.com", id="连不上"),
        pytest.param(b"<html>", b"<html>", (), "压缩包打不开", id="不是压缩包"),
        pytest.param(_zip("a.exe", "b.exe"), _zip("a.exe", "b.exe"), (), "压缩包打不开", id="包里不止一个程序"),
        pytest.param(gzip.compress(PROGRAM)[:-9], gzip.compress(PROGRAM)[:-9], (), "压缩包打不开", id="压缩包不完整"),
    ],
)
@pytest.mark.asyncio
async def test_nothing_is_left_behind_when_it_cannot_be_used(
    tmp_path: Path, content: bytes, checked: bytes, broken: tuple[str | None, ...], says: str
) -> None:
    site = Site(content, broken=broken)
    with pytest.raises(LineError, match=says):
        await ensure_mihomo(tmp_path, package=_package(checked), fetch=site.fetch)
    folder = program_path(tmp_path).parent
    assert not folder.exists() or list(folder.iterdir()) == []


@pytest.mark.asyncio
async def test_folder_that_cannot_be_written(tmp_path: Path) -> None:
    content = gzip.compress(PROGRAM)
    (tmp_path / "tools").write_text("占着位置的文件")
    with pytest.raises(LineError, match="放不进数据文件夹"):
        await ensure_mihomo(tmp_path, package=_package(content), fetch=Site(content).fetch)


@pytest.mark.asyncio
async def test_unsupported_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.machine", lambda: "mips")
    with pytest.raises(LineError, match=r"没有适合这台机器的版本: .* mips"):
        await ensure_mihomo(tmp_path)


def test_packages_point_at_the_pinned_version() -> None:
    for (system, _), package in PACKAGES.items():
        assert re.fullmatch(r"[0-9a-f]{64}", package.sha256)
        assert package.url.endswith(f"-v{VERSION}.{'zip' if system == 'win32' else 'gz'}")
    assert len({package.sha256 for package in PACKAGES.values()}) == len(PACKAGES)
