"""一次性回填: 整理 / 还原改路径时被清空的 ``media_files.mosaic`` (流出 / 破解 / 无码版本标记).

背景: 旧版本整理改名后按新文件名重算 mosaic, 模板里没有版本标记就清成空, 查重从此把流出版当普通版.
本脚本对 mosaic 为空、且在测试模式账本里有 MEDIA_PATH 条目的行, 用最早一条的旧路径重算:
``file_phase_from_path(旧路径)`` 的 mosaic (文件名 / 目录名里的标记).

(fork, 2026-12-19) 不再读旧路径旁的 NFO / .nfo.bak: 整理前的 NFO 是刮削之前生成的旧 NFO, 版本标记不按旧 NFO 来
(用户 12-19), 查重也只认 Amane 自己写的 NFO.

不碰文件系统, 默认 dry-run 只打印将改的行; 加 ``--apply`` 才写库,
写库只改 mosaic 仍为空的行, 可重复执行. 写库走 ``amane.db.script_writes``: amane 要先停掉, 要带 ``--operator`` 与
``--approval`` (用户原话), 写前自动备份到库旁的 ``backups/``, 写完记进修改记录.

用法::

    uv run python scripts/backfill_mosaic.py --data-dir amane/data            # 只看
    uv run python scripts/backfill_mosaic.py --data-dir amane/data --apply --operator <名字> --approval "<用户原话>"    # 真写
"""

import argparse
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from amane.db.script_writes import add_gate_arguments, gated_write, open_gate
from amane.library.journal import ChangeJournal, JournalOp, journal_path_for
from amane.parsing import Mosaic, file_phase_from_path


@dataclass(frozen=True)
class Change:
    media_id: int
    path: str
    old_path: str
    mosaic: Mosaic
    source: str  # "filename"


def first_old_paths(journal_path: Path) -> dict[int, str]:
    """账本里每个文件最早一条 MEDIA_PATH 的旧路径 (整理前的原始位置)."""
    result: dict[int, str] = {}
    for entry in ChangeJournal(journal_path).entries():
        if entry.op is JournalOp.MEDIA_PATH and entry.media_file_id is not None and entry.path:
            result.setdefault(entry.media_file_id, entry.path)  # entries 按 seq 升序
    return result


def plan(db_path: Path, journal_path: Path) -> list[Change]:
    old_paths = first_old_paths(journal_path)
    if not old_paths:
        return []
    changes: list[Change] = []
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as con:
        rows = con.execute("SELECT id, path FROM media_files WHERE mosaic IS NULL").fetchall()
    for media_id, path in rows:
        old = old_paths.get(media_id)
        if old is None:
            continue
        mosaic = file_phase_from_path(old)["mosaic"]
        if mosaic is None:
            continue
        changes.append(Change(media_id, path, old, mosaic, "filename"))
    return changes


def apply(db_path: Path, changes: list[Change]) -> int:
    """只改 mosaic 仍为空的行 (重复执行不会覆盖已有值); 返回实际更新的行数."""
    updated = 0
    with closing(sqlite3.connect(db_path)) as con, con:
        for change in changes:
            cursor = con.execute(
                "UPDATE media_files SET mosaic = ? WHERE id = ? AND mosaic IS NULL",
                (change.mosaic.name, change.media_id),
            )
            updated += cursor.rowcount
    return updated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, help="amane 数据目录 (含 amane.db 与测试模式账本)")
    parser.add_argument("--db", type=Path, help="数据库文件, 默认 <data-dir>/amane.db")
    parser.add_argument("--journal", type=Path, help="测试模式账本, 默认按 data-dir 推出")
    parser.add_argument("--apply", action="store_true", help="真的写库 (默认只打印)")
    add_gate_arguments(parser)  # (fork, Q468)
    args = parser.parse_args(argv)
    db = args.db or (args.data_dir / "amane.db" if args.data_dir else None)
    journal = args.journal or (journal_path_for(args.data_dir) if args.data_dir else None)
    if db is None or journal is None:
        parser.error("需要 --data-dir, 或同时给 --db 与 --journal")
    gate = (  # (fork, Q468)
        open_gate(db, script="backfill_mosaic", operator=args.operator, approval=args.approval) if args.apply else None
    )
    changes = plan(db, journal)
    for change in changes:
        print(f"id={change.media_id} {change.mosaic.value} ({change.source}) <- {change.old_path} | now {change.path}")  # noqa: T201
    if gate is None:
        print(f"将改 {len(changes)} 行")  # noqa: T201
    elif not changes:
        print("没有要改的行, 没有写库")  # noqa: T201
    else:
        with gated_write(gate):
            updated = apply(db, changes)
        print(f"已改 {updated} 行 (共 {len(changes)} 行待改)")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
