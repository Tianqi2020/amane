"""WAL 模式下禁止只 cp 主文件; 事务性 DDL 仅作用于迁移连接, 不影响业务连接."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path

import structlog
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine

from ..config.source_guard import ensure_outside_source_checkout
from . import backup_retention  # (fork) 备份分层保留

logger = structlog.get_logger()

_DEFAULT_KEEP = 5


def register_sqlite_datetime_adapters() -> None:
    """裸 SQL 绑定 date/datetime 前须转为字符串; SQLAlchemy DateTime 列会自行转换.
    格式与 Python 默认一致 (``YYYY-MM-DD[ HH:MM:SS]``), 否则读不出既有数据.
    """
    sqlite3.register_adapter(date, _adapt_date)
    sqlite3.register_adapter(datetime, _adapt_datetime)


def _adapt_date(val: date) -> str:
    return val.isoformat()


def _adapt_datetime(val: datetime) -> str:
    return val.isoformat(" ")


register_sqlite_datetime_adapters()


BACKUP_DIRNAME = "backups"
"""数据目录下存放按需备份 (如孤儿清理前) 的子目录; 迁移前备份仍在数据目录顶层."""


def migrations_dir() -> Path:
    return Path(__file__).parent / "migrations"


def enable_sqlite_transactional_ddl(dbapi_connection: sqlite3.Connection) -> None:
    """Python 3.12+ 非遗留事务模式, 使 DDL 可随事务回滚."""
    dbapi_connection.autocommit = False


def backup_sqlite_database(
    db_path: Path,
    *,
    dest_dir: Path | None = None,
    keep: int = _DEFAULT_KEEP,
    label: str | None = None,
) -> Path | None:
    """online backup API 生成含 WAL 的一致快照. 库文件不存在或大小为 0 时返回 None.

    (fork) 先写 ``.part``, 通过完整性检查才改成正式名, 不通过则删掉并抛 ``RuntimeError``; 之后按
    ``backup_retention`` 的分层规则在后台清理. ``keep`` 只为兼容签名, 不再起作用.
    """
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return None

    dest_dir = dest_dir if dest_dir is not None else db_path.parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")  # 带微秒: 同一秒内两次备份不互相覆盖
    safe_label = (label or "unknown").replace("/", "_")
    bak_path = dest_dir / f"{db_path.name}.pre-migrate-{safe_label}-{stamp}.bak"

    # 在线 backup, 含 WAL; 禁止只复制主文件.
    part = bak_path.with_name(f"{bak_path.name}.part")  # (fork) 写完并检查过才改成正式名
    src = sqlite3.connect(db_path)
    try:
        dst = sqlite3.connect(part)
        try:
            src.backup(dst)
        except BaseException:
            dst.close()
            part.unlink(missing_ok=True)  # 中途失败不留残缺的备份
            raise
        finally:
            dst.close()
    finally:
        src.close()

    # (fork) 新备份立即检查
    check = _check_new_backup(part)
    if check.state is backup_retention.CheckState.BAD:
        part.unlink(missing_ok=True)
        raise RuntimeError(
            f"新做的备份没通过完整性检查, 正在用的数据库很可能已损坏, 已停下. 出问题的库: {db_path}. "
            f"这次的坏备份已删掉; 以前的备份在 {db_path.parent} 和它下面的 {BACKUP_DIRNAME} 里 "
            f"(文件名以 {db_path.name}. 开头、.bak 结尾). 下一步: 停掉程序, 把现在的库连同 -wal / -shm 另存一份, "
            f"再用最近一份好备份换回 {db_path.name}."
        )
    part.replace(bak_path)
    logger.info("sqlite pre-migrate backup created", backup=str(bak_path), source=str(db_path))

    runner = backup_retention.get_cleanup_runner()
    if check.state is backup_retention.CheckState.UNKNOWN:
        logger.warning("new database backup not verified, kept as is", backup=str(bak_path))
    if runner is not None and runner.covers(db_path):
        if check.state is not backup_retention.CheckState.UNKNOWN:
            runner.note_new_backup(bak_path, check)
        runner.request()
    return bak_path


def _check_new_backup(part: Path) -> backup_retention.CheckResult:
    """(fork) 一时检查不了 (被别的程序占着) 隔 1 秒再试, 共 3 次; 不因此拦住升级."""
    check = backup_retention.check_backup(part)
    for _ in range(2):
        if check.state is not backup_retention.CheckState.UNKNOWN:
            break
        time.sleep(1)
        check = backup_retention.check_backup(part)
    return check


def current_revision(db_path: Path) -> str | None:
    """无 version 表或空库返回 None."""
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return None
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn)
            heads = context.get_current_heads()
            if not heads:
                return None
            if len(heads) == 1:
                return heads[0]
            return ",".join(sorted(heads))
    finally:
        engine.dispose()


@lru_cache(maxsize=8)
def _alembic_head_revs(script_location: str, versions_mtime: float) -> frozenset[str]:
    """以 versions 目录 mtime 为缓存键; 同路径追加 revision 后须失效."""
    cfg = Config()
    cfg.set_main_option("script_location", script_location)
    return frozenset(ScriptDirectory.from_config(cfg).get_heads())


def _unknown_revisions(script_location: Path, current: set[str]) -> list[str]:
    """当前 revision 中不存在于脚本树的部分; 缺失项说明库由更新版本写过."""
    cfg = Config()
    cfg.set_main_option("script_location", str(script_location))
    script = ScriptDirectory.from_config(cfg)
    unknown: list[str] = []
    for rev in sorted(current):
        try:
            script.get_revision(rev)
        except CommandError:
            unknown.append(rev)
    return unknown


def needs_upgrade(db_path: Path, *, script_location: Path | None = None) -> bool:
    """当前 revision 是否落后于脚本 head. 空库视为需要升级.

    库中 revision 不在脚本树内时抛 ``RuntimeError``: 库版本高于当前代码, 不能备份或升级.
    """
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return True

    script_location = script_location or migrations_dir()
    versions = script_location / "versions"
    versions_mtime = versions.stat().st_mtime if versions.is_dir() else 0.0
    head_revs = set(_alembic_head_revs(str(script_location), versions_mtime))

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn)
            current = set(context.get_current_heads())
    finally:
        engine.dispose()

    if current == head_revs:
        return False
    unknown = _unknown_revisions(script_location, current)
    if unknown:
        raise RuntimeError(
            f"数据库 {db_path} 的 alembic revision {', '.join(unknown)} 不在当前代码的迁移脚本中; "
            "库版本高于当前代码, 未创建备份, 也未执行升级; 请升级程序, 或从已有备份恢复"
        )
    return True


def _attach_transactional_ddl(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: sqlite3.Connection, _connection_record: object) -> None:
        enable_sqlite_transactional_ddl(dbapi_connection)


def upgrade_sqlite_database(
    db_path: Path,
    *,
    script_location: Path | None = None,
    backup: bool = True,
    backup_keep: int = _DEFAULT_KEEP,
    connection: Connection | None = None,
) -> Path | None:
    """落后 head 且 ``backup`` 时先做 WAL 安全备份. 单次 revision 失败须回滚 DDL 与 version.

    库中 revision 不在脚本树内时抛 ``RuntimeError``, 不写备份.
    """
    script_location = script_location or migrations_dir()
    db_path = Path(db_path)
    ensure_outside_source_checkout(db_path.parent)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if not needs_upgrade(db_path, script_location=script_location):
        logger.debug("sqlite schema already at head", path=str(db_path))
        return None

    # 升级前备份
    bak: Path | None = None
    if backup:
        bak = backup_sqlite_database(
            db_path,
            dest_dir=db_path.parent,
            keep=backup_keep,
            label=current_revision(db_path) or "empty",
        )

    # 应用迁移
    cfg = Config()
    cfg.set_main_option("script_location", str(script_location))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    if connection is not None:
        # 调用方已持有连接, 不另开引擎
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")
        return bak

    # 自建连接须启用事务性 DDL
    engine = create_engine(f"sqlite:///{db_path}")
    _attach_transactional_ddl(engine)
    try:
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            conn.commit()
    finally:
        engine.dispose()

    logger.info("sqlite migrations applied", path=str(db_path), backup=str(bak) if bak else None)
    return bak
