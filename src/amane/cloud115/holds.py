"""「暂停处理」的影片: 115 上的整理、重新打包、上传、下载都跳过它们.

标记归片库管 (``db/holds.py``), 这里只取一次快照并在内存里比对; 清单读不出或还没导入时一律先不执行, 不当成没有标记.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..db.holds import HoldListState, ProcessingHoldUnavailable

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..db.holds import ProcessingHoldSnapshot
    from ..db.repos.cloud115 import FileRow
    from ..db.repository import Repository


class HoldsUnavailable(Exception):
    """不知道哪些影片暂停处理."""


async def film_holds(repo: Repository) -> ProcessingHoldSnapshot:
    """取一次全部标记. 读不出或清单还没导入时抛 ``HoldsUnavailable``."""
    try:
        snapshot = await repo.processing_hold_snapshot()
    except ProcessingHoldUnavailable as exc:
        raise HoldsUnavailable("读不出「暂停处理」的影片清单, 先不执行: 115 上的文件没有改动") from exc
    if snapshot.state is not HoldListState.READY:
        raise HoldsUnavailable("「暂停处理」的影片清单还没导入, 先不执行: 115 上的文件没有改动")
    return snapshot


def paused_files(rows: Iterable[FileRow], holds: ProcessingHoldSnapshot) -> set[str]:
    """暂停处理的影片的文件 id: 认出的番号、手动填的番号、路径里的任一级名字, 有一个对上就算 (执行时逐项也这样查)."""
    if not holds.keys:
        return set()
    answers: dict[str, bool] = {}

    def held(text: str) -> bool:
        if text not in answers:
            answers[text] = holds.holds(text)
        return answers[text]

    def names(row: FileRow) -> list[str]:
        *folders, name = row.path.split("/")[1:]
        return [text for text in (row.number, row.manual_number, name.rsplit(".", 1)[0], *folders) if text]

    return {row.id for row in rows if any(held(text) for text in names(row))}
