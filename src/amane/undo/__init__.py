"""(fork) 撤销记录: 删除与改动之前留前像, 能放回.

用法 (在写事务里)::

    async with recording(
        session, kind="comment_delete", title="删除评论", action="delete_comment", entity="metadata", entity_id=meta_id
    ) as rec:
        await rec.capture("comments", [comment_id])  # 前像, 含会被连带的子表行; 留档文件此时写好
        await session.delete(comment)  # 照常改库
        await rec.commit()  # 取后像、写记录、提交

没走到 ``commit`` 就离开 (出错、提前返回) 时留档文件删掉, 事务由调用方回滚. 留档写不进抛 ``UndoWriteError``, 整步不做.
放回见 ``amane.undo.restore``.
"""

from .capture import BATCH_SIZE, Recorder, Staged, new_batch, recording, referencing, staged
from .discard import FILES_KIND, ROWS_KIND, encode_row, files_dir, move_files
from .restore import HANDLERS, RestoreBlocked, RestoreResult, restore
from .store import UndoWriteError, read_archive, undo_dir

__all__ = [
    "BATCH_SIZE",
    "FILES_KIND",
    "HANDLERS",
    "ROWS_KIND",
    "Recorder",
    "RestoreBlocked",
    "RestoreResult",
    "Staged",
    "UndoWriteError",
    "encode_row",
    "files_dir",
    "move_files",
    "new_batch",
    "read_archive",
    "recording",
    "referencing",
    "restore",
    "staged",
    "undo_dir",
]
