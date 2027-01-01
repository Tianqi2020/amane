"""(fork, Q615) 迁移失败后重启: 库没变就复用上次那份迁移前备份, 不每次再写一份.

标记文件 ``<库名>.upgrade-pending.json`` 记起始版本、备份名和大小、主库与 WAL 的大小和修改时间、上次的错误;
迁移成功即删. 任何一项对不上就当没有标记, 重新备份.
"""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

import structlog

logger = structlog.get_logger()


@dataclass(frozen=True)
class Marker:
    revision: str
    backup: str
    backup_size: int
    fingerprint: list[int]
    error: str = ""


def _path(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.name}.upgrade-pending.json")


def _fingerprint(db_path: Path) -> list[int]:
    found: list[int] = []
    for file in (db_path, db_path.with_name(f"{db_path.name}-wal")):
        stat = file.stat() if file.is_file() else None
        # 空的 WAL 和没有 WAL 是一回事
        found += [stat.st_size, stat.st_mtime_ns] if stat is not None and stat.st_size else [0, 0]
    return found


def read(db_path: Path) -> Marker | None:
    try:
        return Marker(**json.loads(_path(db_path).read_text(encoding="utf-8")))
    except OSError, ValueError, TypeError:
        return None


def reusable_backup(db_path: Path, revision: str) -> Path | None:
    marker = read(db_path)
    if marker is None or marker.revision != revision or marker.fingerprint != _fingerprint(db_path):
        return None
    backup = db_path.parent / marker.backup
    if not backup.is_file() or backup.stat().st_size != marker.backup_size:
        return None
    return backup


def write(db_path: Path, revision: str, backup: Path, *, error: str = "") -> None:
    """写不了只记 warning: 下次启动多备份一份."""
    try:
        relative = backup.relative_to(db_path.parent).as_posix()
        marker = Marker(revision, relative, backup.stat().st_size, _fingerprint(db_path), error)
        _path(db_path).write_text(json.dumps(asdict(marker), ensure_ascii=False), encoding="utf-8")
    except OSError, ValueError:
        logger.warning("upgrade marker not written", path=str(_path(db_path)), exc_info=True)


def clear(db_path: Path) -> None:
    try:
        _path(db_path).unlink(missing_ok=True)
    except OSError:
        logger.warning("upgrade marker not removed", path=str(_path(db_path)), exc_info=True)
