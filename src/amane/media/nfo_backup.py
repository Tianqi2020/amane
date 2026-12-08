"""整理覆盖 NFO 前的备份, 以及按视频还原备份. 只动 NFO 文件, 不碰数据库.

备份只做一次: 备份已存在时说明原件早已保存, 现有 NFO 是 Amane 写的, 直接覆盖.
"""

from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

import structlog

from ..library import fsops
from ..parsing.nfo_files import NFO_SUFFIX, is_nfo, is_nfo_backup, nfo_backup_path
from ..utils.threads import in_thread

logger = structlog.get_logger()


@in_thread
def backup_existing_nfo(nfo_path: Path, *, library_root: Path | None = None) -> bool:
    """``nfo_path`` 已存在且尚无备份时改名为备份; 返回是否改名."""
    backup = nfo_backup_path(nfo_path)
    if not nfo_path.is_file() or backup.exists():
        return False
    fsops.move(nfo_path, backup, library_root=library_root, mover=fsops.rename)
    logger.info("nfo backed up", path=str(nfo_path), backup=str(backup))
    return True


class RestoreOutcome(StrEnum):
    RESTORED = "restored"
    NO_BACKUP = "no_backup"
    AMBIGUOUS = "ambiguous"
    """视频旁没有同名备份, 而其它备份不止一个, 无法确定该还原哪个."""
    FAILED = "failed"


class NfoLookup(StrEnum):
    """视频旁定位 NFO / 备份失败的原因."""

    NONE = "none"
    AMBIGUOUS = "ambiguous"
    """没有同名文件, 而其它候选不止一个, 无法确定取哪个."""


def locate_beside_video(video_path: Path, same_name: Path, matches: Callable[[Path], bool]) -> Path | NfoLookup:
    """NFO 与备份共用的定位口径: 同名文件优先, 否则取视频所在目录里唯一的候选 (``matches`` 判定候选)."""
    if same_name.is_file():
        return same_name
    try:
        others = [p for p in video_path.parent.iterdir() if p.is_file() and matches(p)]
    except OSError:
        return NfoLookup.NONE
    if len(others) > 1:
        return NfoLookup.AMBIGUOUS
    return others[0] if others else NfoLookup.NONE


def find_nfo(video_path: Path) -> Path | NfoLookup:
    """``{视频名}.nfo``, 否则目录里唯一的 ``.nfo`` (``movie.nfo`` 一类非同名原件)."""
    return locate_beside_video(video_path, video_path.with_suffix(NFO_SUFFIX), is_nfo)


def _find_backup(video_path: Path) -> Path | RestoreOutcome:
    found = locate_beside_video(video_path, nfo_backup_path(video_path.with_suffix(NFO_SUFFIX)), is_nfo_backup)
    if found is NfoLookup.AMBIGUOUS:
        return RestoreOutcome.AMBIGUOUS
    if found is NfoLookup.NONE:
        return RestoreOutcome.NO_BACKUP
    return found


@in_thread
def restore_nfo_backup(video_path: Path, *, library_root: Path | None = None) -> RestoreOutcome:
    """把视频旁的备份改回 NFO, 先删去 Amane 写出的同名 NFO.

    同名备份 (``{视频名}.nfo.bak``) 优先; 没有时取目录中唯一的备份, 覆盖 ``movie.nfo`` 一类非同名原件.
    """
    found = _find_backup(video_path)
    if isinstance(found, RestoreOutcome):
        return found
    target = found.with_name(found.name[: -len(".bak")])
    try:
        fsops.remove(target, library_root=library_root, missing_ok=True)
        fsops.move(found, target, library_root=library_root, mover=fsops.rename)
    except OSError as exc:
        logger.warning("nfo restore failed", backup=str(found), error=str(exc))
        return RestoreOutcome.FAILED
    logger.info("nfo restored", path=str(target))
    return RestoreOutcome.RESTORED
