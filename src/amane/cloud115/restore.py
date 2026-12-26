"""复制归档方式下: 原件现在只在归档里的文件 (以前移进去、还没复制回去).

整理清单、重新打包挑选与换包都用这一个判断: 这样的文件先复制回原文件夹, 才能删、改、换.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .plan import MovedAway, only_in_archive

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .scope import Scope


async def moved_away(repo: Repository, scope: Scope) -> MovedAway:
    """移进归档还没回去的 (见 ``MovedAway``). 只在复制归档方式下用."""
    moved = {
        file_id
        for file_id, before, after in await repo.cloud115_move_records()
        if not scope.archived(before) and scope.archived(after)
    }
    if not moved:
        return MovedAway({}, {})
    restored, unrenamed = await repo.cloud115_restores()
    return only_in_archive(await repo.cloud115_files(), await repo.cloud115_marks(), scope, moved, restored, unrenamed)


async def originals_only_in_archive(repo: Repository, scope: Scope) -> dict[str, str]:
    """唯一一份在归档里的: 文件 id → 原来的路径."""
    return (await moved_away(repo, scope)).only_copy
