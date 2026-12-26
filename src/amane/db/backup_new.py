"""(fork) 刚做完的迁移前备份: 检查, 改成正式名, 记下结果并交给后台清理."""

from __future__ import annotations

import contextlib
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import structlog

from . import backup_retention
from .backup_check import digest_of, row_counts
from .backup_entries import save_entries
from .backup_manual import export_manual

logger = structlog.get_logger()
BACKUP_DIRNAME = "backups"
_ATTEMPTS = 3


def copy_counted(src: sqlite3.Connection, dst: sqlite3.Connection) -> dict[str, int]:
    """在线备份, 返回原库在同一时刻 (同一个读事务里) 每张表的行数."""
    src.execute("BEGIN")
    try:
        rows = row_counts(src)
        src.backup(dst)
    finally:
        src.rollback()
    return rows


def finish_backup(part: Path, bak_path: Path, db_path: Path, source_rows: dict[str, int]) -> Path:
    """检查写好的 ``part`` 并改名为 ``bak_path``, 登记它的行数、指纹和版本, 返回备份实际所在的路径.

    结构损坏或行数和原库对不上时删掉它并抛 ``RuntimeError`` (拦住升级); 检查不了或改名不成都不拦: 改名不成就留着 ``.part``,
    满一天后由清理任务检查并改回正式名.
    """
    check = _check(part)
    if check.state is backup_retention.CheckState.BAD:
        _reject(part, db_path, check.detail)
    if check.state is not backup_retention.CheckState.UNKNOWN and check.rows != source_rows:
        _reject_counts(part, db_path, source_rows, check.rows)
    if check.detail:
        logger.warning("new database backup has problems", backup=str(bak_path), detail=check.detail)

    target = bak_path
    if not _rename(part, bak_path):
        target = part
        logger.warning("new database backup kept under temporary name", backup=str(part))
    logger.info("sqlite pre-migrate backup created", backup=str(target), source=str(db_path))
    backups = db_path.parent / BACKUP_DIRNAME
    main = db_path.name == "amane.db" and target is bak_path
    if main or backups in bak_path.parents or (db_path.parent / "amane.db").is_file():
        backup_retention.ensure_records(db_path.parent)  # 要在留下登记、清单之前: 有痕迹没记录算丢了
    if check.state is not backup_retention.CheckState.UNKNOWN:
        check = replace(check, sha256=digest_of(target))
        backup_retention.write_manifest(bak_path, check)
    if main:
        # 备份本身已经好了: 旁边的小文件出什么错都不能拦升级
        for what, write in (
            ("entry list", lambda: save_entries(bak_path)),
            ("manual data", lambda: export_manual(bak_path, backups)),
        ):
            try:
                write()
            except Exception:
                logger.warning("backup side file not written", backup=str(bak_path), what=what, exc_info=True)

    runner = backup_retention.get_cleanup_runner()
    if runner is not None and runner.covers(db_path):
        if target is bak_path and check.state is not backup_retention.CheckState.UNKNOWN:
            runner.note_new_backup(bak_path, check)
        runner.request()
    return target


def _reject_counts(part: Path, db_path: Path, source: dict[str, int], backup: dict[str, int]) -> None:
    differ = [t for t in sorted({*source, *backup}) if source.get(t) != backup.get(t)]
    detail = ", ".join(f"{t} 原库 {source.get(t, '无')} 行、备份 {backup.get(t, '无')} 行" for t in differ[:5])
    logger.error("database backup row counts differ", database=str(db_path), detail=detail)
    with contextlib.suppress(OSError):
        part.unlink(missing_ok=True)
    raise RuntimeError(
        f"新做的备份和原库行数对不上 ({detail}), 已停下, 原库 {db_path} 没有改动. "
        "请确认没有别的程序在写这个库、硬盘有剩余空间, 然后重新启动."
    )


def _check(part: Path) -> backup_retention.CheckResult:
    """一时检查不了 (被别的程序占着) 隔 1 秒再试, 共 3 次."""
    check = backup_retention.check_backup(part, with_digest=False)
    for _ in range(_ATTEMPTS - 1):
        if check.state is not backup_retention.CheckState.UNKNOWN:
            break
        time.sleep(1)
        check = backup_retention.check_backup(part, with_digest=False)
    return check


def _rename(src: Path, dst: Path) -> bool:
    """Windows 上文件被杀软 / 索引器短暂占用会抛 ``PermissionError``, 重试几次 (同 ``net/http.py``)."""
    for attempt in range(_ATTEMPTS):
        try:
            src.replace(dst)
            return True
        except PermissionError:
            if attempt < _ATTEMPTS - 1:
                time.sleep(0.2)
    return False


def _reject(part: Path, db_path: Path, detail: str) -> None:
    source = backup_retention.check_backup(db_path, with_digest=False)
    logger.error("database backup failed check", database=str(db_path), backup=detail, source=source.detail)
    # 删不掉 (被占用) 也要把下面这段说明报出来; 留下的 .part 由清理任务处理
    with contextlib.suppress(OSError):
        part.unlink(missing_ok=True)
    name = db_path.name
    older = (
        f"以前的备份在 {db_path.parent} 和它下面的 {backup_retention.BACKUP_DIRNAME} 里 "
        f"(文件名以 {name}. 开头、.bak 结尾)"
    )
    if source.state is backup_retention.CheckState.OK:
        raise RuntimeError(
            f"新做的备份没通过完整性检查, 但原库 {db_path} 检查是好的, 是这次备份没写好, 已停下. "
            f"请检查硬盘剩余空间和硬盘健康, 然后重新启动. {older}."
        )
    raise RuntimeError(
        f"新做的备份没通过完整性检查, 正在用的数据库很可能已损坏, 已停下. 出问题的库: {db_path}. "
        f"这次的坏备份已删掉; {older}. 下一步: 停掉程序, 把现在的 {name} 连同 {name}-wal、{name}-shm "
        f"一起移走, 再把最近一份好备份改名成 {name} 放回原处."
    )
