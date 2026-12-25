"""(fork) 分类 / 演员合并在修改记录里的那一条: 只记指向哪条查重记录, 放回就是撤销那次合并.

合并的撤销依据 (实体整行、演员存档、别名规则、逐片名单) 全在查重记录的 ``affected`` 里, 不另存一份.
"""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from ...undo import RestoreBlocked, RestoreResult, read_archive
from ..models import FacetDedupStatus
from ..repo_types import UndoConflictError
from ..undo_models import UndoRecord

if TYPE_CHECKING:
    from ..repository import Repository

MERGE_KIND = "facet_merge"


async def restore_merge(repo: Repository, directory: Path, record: UndoRecord) -> RestoreResult:
    try:
        payload = (await asyncio.to_thread(read_archive, directory, record.file))["payload"]
    except OSError as exc:
        raise RestoreBlocked("留档读不了, 可以到分类查重页撤销这次合并") from exc
    review = await repo.get_facet_dedup_review(payload["review_id"])
    if review is None:
        raise RestoreBlocked("这次合并的记录已经不在, 撤销不了")
    if review.status not in (FacetDedupStatus.MERGED, FacetDedupStatus.AUTO_MERGED):
        return RestoreResult(already=True)  # 在分类查重页撤销过了
    try:
        undone = await repo.undo_facet_group(payload["review_id"], reopen=payload["reopen"])
    except (ValueError, UndoConflictError) as exc:
        raise RestoreBlocked(str(exc)) from exc
    if undone is None:
        raise RestoreBlocked("这次合并的记录已经不在, 撤销不了")
    result = RestoreResult(restored=len(undone.restored) + len(undone.review.names))
    result.merges_undone.append((str(review.kind), list(undone.restored)))
    if undone.skipped:
        result.notes.append(f"{undone.skipped} 部影片合并之后又改过, 保留现在的值")
    if undone.skipped_fields or undone.skipped_groups:
        kept = "、".join([*undone.skipped_fields, *undone.skipped_groups])
        result.notes.append(f"留下的那个演员有资料合并之后又改过, 没有还原: {kept}")
    if undone.name_conflicts:
        result.notes.append(f"这些名字之后又建了同名条目, 没有按原样建回: {'、'.join(undone.name_conflicts)}")
    if payload["reopen"]:
        result.notes.append("这组已退回分类查重的待审")
    return result
