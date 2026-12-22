"""「暂停处理」的影片: 115 上的整理、重新打包、上传、下载都跳过它们.

标记归片库管, 这里只用它按番号查的结果; 清单读不出或还没导入时一律先不执行, 不当成没有标记.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..db.repository import Repository


class HoldsUnavailable(Exception):
    """读不出哪些影片暂停处理."""

    def __init__(self) -> None:
        super().__init__("读不出「暂停处理」的影片清单 (或还没导入), 先不执行: 115 上的文件没有改动")


class FilmHolds(Protocol):
    def holds(self, number: str) -> bool:
        """这个番号是否暂停处理 (写法不用统一; 不在片库里的番号也认)."""
        ...


async def film_holds(repo: Repository) -> FilmHolds:
    """取一次全部标记, 之后在内存里比对. 取不到时抛 ``HoldsUnavailable``."""
    raise HoldsUnavailable
