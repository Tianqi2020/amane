"""转码用的文件夹: 转好的文件放哪, 换下来的旧文件放哪. 都必须在媒体库外面."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ..concurrency.detached import within
from ..utils.path import path_is_under, resolved_path

if TYPE_CHECKING:
    from ..db.repository import Repository


class BadFolder(Exception):
    """文件夹不能用, 说明给用户看."""


async def outside_libraries(repo: Repository, chosen: str, what: str) -> Path:
    """``chosen`` 存在且不在媒体库里时返回它, 否则抛 ``BadFolder``: 在库里的话, 库的扫描会把这些文件当成影片. ``what``: 它是放什么的.

    它或某个媒体库所在的盘没有响应时抛 ``Stalled``.
    """
    root = Path(chosen)
    if not chosen or not root.is_absolute() or not await within(root.is_dir, path=root):
        raise BadFolder(f"{what}的文件夹不存在: {chosen}" if chosen else f"还没有设置{what}的文件夹")
    roots = [Path(item) for library in await repo.list_libraries() for item in library.roots]
    real = await within(partial(resolved_path, root), path=root)
    for item in roots:
        if path_is_under(real, await within(partial(resolved_path, item), path=item)):
            raise BadFolder(f"{what}的文件夹不能在媒体库里: {item}")
    return root
