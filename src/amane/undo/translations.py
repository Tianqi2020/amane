"""(fork) 清空译文缓存之前整库备一份, 放回时只补缺 (清空之后新翻的保留)."""

import asyncio
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord
from .restore import HANDLERS, RestoreResult
from .store import UndoWriteError, undo_dir

KIND = "translation_cache_clear"
_SPARE_BYTES = 500 * 1024 * 1024


def backup_translations(source: Path, target: Path) -> int:
    """在线备份 (含 WAL), 落盘后换名; 返回字节数. 剩余空间不够或写不进抛 ``UndoWriteError``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    wal = source.with_name(source.name + "-wal")
    needed = source.stat().st_size + (wal.stat().st_size if wal.is_file() else 0)
    free = shutil.disk_usage(target.parent).free
    if free < needed + _SPARE_BYTES:
        raise UndoWriteError(f"剩余空间不够备份译文库 (要 {needed >> 20} MB 另留 500 MB, 现有 {free >> 20} MB)")
    part = target.with_name(target.name + ".part")
    try:
        with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(part)) as dst:
            src.backup(dst)
        with part.open("rb+") as fh:
            os.fsync(fh.fileno())
        part.replace(target)
    except (OSError, sqlite3.Error) as exc:
        part.unlink(missing_ok=True)
        raise UndoWriteError(f"译文库备份失败: {exc}") from exc
    return target.stat().st_size


def _merge_back(backup: Path, live: Path) -> int:
    with closing(sqlite3.connect(live, timeout=30)) as conn:
        conn.execute("ATTACH DATABASE ? AS old", (str(backup),))
        saved = [r[1] for r in conn.execute("PRAGMA old.table_info(translations)")]
        present = {r[1] for r in conn.execute("PRAGMA main.table_info(translations)")}
        columns = ", ".join(f'"{c}"' for c in saved if c in present and c != "id")
        cur = conn.execute(
            f"INSERT OR IGNORE INTO main.translations ({columns}) SELECT {columns} FROM old.translations"
        )
        conn.commit()
        return max(0, cur.rowcount)


async def _restore(session: AsyncSession, record: UndoRecord, payload: dict[str, Any], result: RestoreResult) -> None:
    directory = undo_dir(session)
    backup = directory / payload["backup"]
    live = directory.parent.parent / "translations.db"
    if not backup.is_file():
        result.missing.append({"table": "translations", "id": "", "reason": "备份文件已经不在"})
        return
    if not live.is_file():
        await asyncio.to_thread(shutil.copy2, backup, live)
        result.notes.append("译文库整份放回")
        result.restored += 1
        return
    count = await asyncio.to_thread(_merge_back, backup, live)
    result.restored += count
    result.notes.append(f"放回 {count} 条译文; 清空之后新翻的保留")


HANDLERS[KIND] = _restore
