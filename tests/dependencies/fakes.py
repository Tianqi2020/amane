"""依赖项测试共用的替身."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import platform
import sys
import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from amane.dependencies.fetch import FetchError
from amane.dependencies.programs import Asset, GithubProgram
from amane.sr.tool import normalize_arch

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from amane.dependencies.fetch import Progress

HERE = (sys.platform, normalize_arch(platform.machine()))


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def zipped(files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


@dataclass
class Site:
    """官方网站: 地址里包含键就返回对应的内容, 没有的访问不到."""

    pages: dict[str, str] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    asked: list[str] = field(default_factory=list)

    def _find[T](self, table: Mapping[str, T], url: str) -> T:
        self.asked.append(url)
        found = next((content for part, content in table.items() if part in url), None)
        if found is None:
            raise FetchError("HTTP 404")
        return found

    async def text(self, url: str) -> str:
        return self._find(self.pages, url)

    async def file(self, url: str, target: Path, progress: Progress) -> str:
        await asyncio.sleep(0)
        content = self._find(self.files, url)
        await asyncio.to_thread(target.write_bytes, content)
        progress(len(content), len(content))
        return sha(content)


PROGRAM = b"#!/bin/sh\nexit 0\n"
PINNED = gzip.compress(PROGRAM)


def tool(
    content: bytes = PINNED, *, version: str = "1.0.0", checked: bytes | None = None, **asset: object
) -> GithubProgram:
    """固定版本是 ``version``、官方包是 ``content`` 的程序. ``checked`` 是校验值对应的内容."""
    package = Asset("tool-{version}.pkg", sha(content if checked is None else checked), **asset)  # pyright: ignore[reportArgumentType]
    return GithubProgram("tool", "maker/tool", version, {HERE: package})


@dataclass
class Steps:
    """记下操作里汇报过的步骤."""

    said: list[str] = field(default_factory=list)

    def step(self, text: str) -> None:
        self.said.append(text)

    def progress(self, done: int, total: int | None) -> None:
        pass
