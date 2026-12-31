"""(fork) 「删除弃置片的数据」里主库之外的部分怎么留、怎么放回.

缓存文件挪进记录旁的 ``<记录名>.files/`` (路径记在记录里), 第一、二层的行连同所在库文件记在记录里; 记录过了保留期限时
文件与记录一起删掉.
"""

import asyncio
import base64
import shutil
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlmodel.ext.asyncio.session import AsyncSession

from ..db.undo_models import UndoRecord
from .restore import HANDLERS
from .store import undo_dir

if TYPE_CHECKING:
    from .restore import RestoreResult

FILES_KIND = "discard_files"
ROWS_KIND = "discard_rows"
LINKS_KEY = "snapshot_links"
"""记录里第一层库的这一项不是表, 是接链时改过的指针 (``sources.film_delete``)."""


def files_dir(directory: Path, record_file: str) -> Path:
    return directory / f"{record_file}.files"


def encode_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: {"$b64": base64.b64encode(v).decode()} if isinstance(v, bytes) else v for k, v in row.items()}


def _decode(value: Any) -> Any:
    return base64.b64decode(value["$b64"]) if isinstance(value, dict) and "$b64" in value else value


def move_files(data_dir: Path, target: Path, files: list[dict[str, str]]) -> list[Path]:
    """按清单把缓存文件挪进 ``target``; 返回挪不动的 (被别的程序占着): 原样留着, 调用方这次别删, 下次启动再做."""
    stuck: list[Path] = []
    for item in files:
        source = data_dir / item["from"]
        if not source.is_file():
            continue
        target.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(source, target / item["kept"])
        except OSError:
            stuck.append(source)
    return stuck


def _move_back(data_dir: Path, source: Path, files: list[dict[str, str]]) -> tuple[int, int]:
    back = lost = 0
    for item in files:
        kept, original = source / item["kept"], data_dir / item["from"]
        if original.is_file():
            continue
        if not kept.is_file():
            lost += 1
            continue
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(kept, original)
        back += 1
    return back, lost


def _relink_back(conn: sqlite3.Connection, links: list[dict[str, Any]]) -> None:
    """(fork) 删片时为接链改过的快照指针改回去: 只改「记 0」和「改指别的行」且现值没再变的; 改回当前行的不动 (那是修正错链)."""
    for link in links:
        if link["to_by"] is None:
            continue
        conn.execute(
            "UPDATE snapshots SET superseded_by = ?, superseded_at = ? WHERE id = ? AND superseded_by = ? "
            "AND EXISTS (SELECT 1 FROM snapshots WHERE id = ?)",
            [link["from_by"], link["from_at"], link["id"], link["to_by"], link["from_by"]],
        )


def _insert_rows(db_path: str, tables: Mapping[str, list[dict[str, Any]]]) -> int:
    added = 0
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        with conn:
            for table, rows in tables.items():
                if table == LINKS_KEY:
                    continue
                present = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
                for row in rows:
                    columns = [c for c in row if c in present]
                    if not columns:
                        continue
                    names = ", ".join(f'"{c}"' for c in columns)
                    marks = ", ".join("?" * len(columns))
                    sql = f'INSERT OR IGNORE INTO "{table}" ({names}) VALUES ({marks})'
                    added += conn.execute(sql, [_decode(row[c]) for c in columns]).rowcount
            _relink_back(conn, tables.get(LINKS_KEY, []))  # 行都放回之后
    finally:
        conn.close()
    return added


async def _restore_files(
    session: AsyncSession, record: UndoRecord, payload: dict[str, Any], result: RestoreResult
) -> None:
    directory = undo_dir(session)
    back, lost = await asyncio.to_thread(
        _move_back, directory.parent.parent, files_dir(directory, record.file), payload["files"]
    )
    result.restored += back
    if lost:
        result.notes.append(f"{lost} 个缓存文件已经不在, 需要时会重新下载")


async def _restore_rows(
    session: AsyncSession, record: UndoRecord, payload: dict[str, Any], result: RestoreResult
) -> None:
    for store in payload["stores"]:
        if not Path(store["db"]).is_file():
            result.notes.append("来源记录的库文件不在了, 这部分没有放回")
            continue
        result.restored += await asyncio.to_thread(_insert_rows, store["db"], store["tables"])


HANDLERS[FILES_KIND] = _restore_files
HANDLERS[ROWS_KIND] = _restore_rows
