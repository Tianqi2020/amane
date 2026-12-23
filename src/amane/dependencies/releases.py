"""(fork) 各软件的官方最新版从哪里查."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, TypeAdapter, ValidationError

from .base import DependencyError, Latest

if TYPE_CHECKING:
    from .fetch import Fetch

_PAGES = 10
_WINRAR_PAGE = "https://www.rarlab.com/download.htm"
_WINRAR_SETUP = re.compile(r"/rar/winrar-x64-(\d)(\d\d)\.exe")


class _Asset(BaseModel):
    name: str
    browser_download_url: str
    digest: str | None = None


class _Release(BaseModel):
    tag_name: str
    html_url: str
    draft: bool = False
    prerelease: bool = False
    assets: list[_Asset] = []

    @property
    def version(self) -> Version | None:
        try:
            return Version(self.tag_name.removeprefix("v"))
        except InvalidVersion:
            return None


class _NpmPackage(BaseModel):
    version: str


_RELEASES = TypeAdapter(list[_Release])


async def github_latest(fetch: Fetch, repo: str, asset: str | None = None) -> Latest:
    """版本号最大的正式版. ``asset`` 是安装包的文件名写法; 发布页没给校验值时不返回安装包, 只能提醒."""
    newest = await _newest_stable(fetch, repo)
    number = newest.tag_name.removeprefix("v")
    wanted = asset.format(version=number) if asset else None
    package = next((item for item in newest.assets if item.name == wanted), None)
    digest = (package.digest or "") if package is not None else ""
    if package is None or not digest.startswith("sha256:"):
        return Latest(number, newest.html_url)
    return Latest(number, newest.html_url, package.browser_download_url, digest.removeprefix("sha256:").lower())


async def _newest_stable(fetch: Fetch, repo: str) -> _Release:
    """有的仓库把每日构建也发在一起: 一页里没有正式版就看下一页."""
    for page in range(1, _PAGES + 1):
        url = f"https://api.github.com/repos/{repo}/releases?per_page=30&page={page}"
        try:
            releases = _RELEASES.validate_json(await fetch.text(url))
        except ValidationError:
            raise DependencyError("GitHub 的发布列表认不出") from None
        stable = [
            (version, release)
            for release in releases
            if not release.draft and not release.prerelease and (version := release.version) is not None
        ]
        if stable:
            return max(stable, key=lambda item: item[0])[1]
        if not releases:
            break
    raise DependencyError("GitHub 上没有正式版")


async def npm_latest(fetch: Fetch, package: str) -> Latest:
    try:
        found = _NpmPackage.model_validate_json(await fetch.text(f"https://registry.npmjs.org/{package}/latest"))
    except ValidationError:
        raise DependencyError("npm 的回答认不出") from None
    return Latest(found.version, f"https://www.npmjs.com/package/{package}")


async def winrar_latest(fetch: Fetch) -> Latest:
    """官方没有查询接口, 版本号取自下载页上英文 64 位安装包的文件名."""
    found = _WINRAR_SETUP.search(await fetch.text(_WINRAR_PAGE))
    if found is None:
        raise DependencyError("WinRAR 的下载页认不出版本号")
    return Latest(f"{found[1]}.{found[2]}", _WINRAR_PAGE)
