"""(fork) 备份的回收文件夹: 清理时先改名移进 ``backups/trash/<时刻>/<原来的相对路径>``, 满 14 天才真删.

同一个盘上改名, 不复制; 占用另算, 不进备份的总量上限. 要用就把文件移回 ``<数据目录>/<原来的相对路径>``.
一次移走的一份备份 (连同旁文件) 占一个时刻文件夹; 不是这样起名的文件夹不碰.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..utils.path import is_name_surrogate_dir
from .backup_files import replace_with_retry

TRASH_DIRNAME = "trash"
KEEP = timedelta(days=14)
MAX_BYTES = 20 * 1024**3
"""回收文件夹的上限: 超过就提前真删最旧的."""
LOW_DISK_BYTES = 20 * 1024**3
"""剩余空间低于它只提醒, 不提前真删."""

_FOLDER = re.compile(r"(\d{8}T\d{12})Z(?:-\d+)?")


@dataclass(frozen=True)
class Trashed:
    """回收文件夹里的一份."""

    folder: Path
    file: str
    """原来的位置 (相对数据目录)."""
    path: Path
    moved_at: datetime
    size: int
    """连同旁文件."""

    @property
    def purge_at(self) -> datetime:
        return self.moved_at + KEEP


def free_bytes(folder: Path) -> int | None:
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def new_folder(root: Path, now: datetime) -> Path:
    """``root`` 是 ``backups/``; 同一时刻的几份各占一个."""
    base = root / TRASH_DIRNAME / f"{now.astimezone(UTC):%Y%m%dT%H%M%S%f}Z"
    folder, number = base, 1
    while os.path.lexists(folder):
        number += 1
        folder = base.with_name(f"{base.name}-{number}")
    return folder


def move_in(data_dir: Path, folder: Path, rel: str) -> None:
    target = folder / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    replace_with_retry(data_dir / rel, target)


def remove_empty(folder: Path) -> None:
    """自下而上删空文件夹; 里面还有东西就留着."""
    for parent, _, _ in os.walk(folder, topdown=False):
        try:
            Path(parent).rmdir()
        except OSError:
            return


def _files(folder: Path) -> Iterator[tuple[Path, int]]:
    for parent, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if not is_name_surrogate_dir(Path(parent, d))]
        for name in names:
            path = Path(parent, name)
            try:
                st = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                yield path, st.st_size


def listing(root: Path) -> list[Trashed]:
    """最早移走的在前. 主文件被用户移回去了的, 用剩下的第一个旁文件代表."""
    trash = root / TRASH_DIRNAME
    if trash.is_symlink() or not trash.is_dir() or is_name_surrogate_dir(trash):
        return []
    found: list[Trashed] = []
    for folder in sorted(trash.iterdir()):
        match = _FOLDER.fullmatch(folder.name)
        if match is None or not folder.is_dir() or is_name_surrogate_dir(folder):
            continue
        files = sorted(_files(folder))
        if not files:
            remove_empty(folder)
            continue
        main = next((path for path, _ in files if path.name.endswith(".bak")), files[0][0])
        found.append(
            Trashed(
                folder=folder,
                file=main.relative_to(folder).as_posix(),
                path=main,
                moved_at=datetime.strptime(match[1], "%Y%m%dT%H%M%S%f").replace(tzinfo=UTC),
                size=sum(size for _, size in files),
            )
        )
    return sorted(found, key=lambda t: (t.moved_at, t.folder.name))


def erase(item: Trashed) -> None:
    """真删; 删不掉抛 ``OSError``."""
    for path, _ in list(_files(item.folder)):
        path.unlink()
    remove_empty(item.folder)
