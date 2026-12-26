"""(fork) 封存与认人: 记录丢了时把在场的备份封存 (从此不移走、不真删), 钉住 / 封存的备份改名、挪位置后按大小、
修改时间和指纹认出来.

封存记在两处: 状态文件 (``backup_state``) 和备份旁的标记 ``<备份>.sealed``. 任何一处说封存就算封存.
钉子同样在备份旁放标记 ``<备份>.pinned`` (内容见 ``backup_state``).
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .backup_files import write_json

SEAL_SUFFIX = ".sealed"
PIN_SUFFIX = ".pinned"
_UNKNOWN_TIME = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Print:
    """认出同一份文件用的: 主文件的大小、修改时间、内容指纹 (没算过为 ``None``)."""

    size: int
    mtime_ns: int
    sha256: str | None = None


@dataclass(frozen=True)
class Seal:
    at: datetime
    cause: tuple[str, ...] = ()
    """封存时对不上的记录文件."""
    mark: Print | None = None
    released: bool = False
    """用户在页面上移走了 (或说了不用再找): 不再提醒找不到; 文件又出现在原处时仍算封存."""


def print_data(mark: Print) -> dict[str, Any]:
    return {"size": mark.size, "mtime_ns": mark.mtime_ns, "sha256": mark.sha256}


def parse_print(raw: Any) -> Print | None:
    """结构不对抛异常; ``None`` 照样返回 ``None``."""
    if raw is None:
        return None
    sha256 = raw.get("sha256")
    return Print(int(raw["size"]), int(raw["mtime_ns"]), None if sha256 is None else str(sha256))


def seal_data(seal: Seal) -> dict[str, Any]:
    data: dict[str, Any] = {"at": seal.at.isoformat(), "cause": list(seal.cause)}
    if seal.mark is not None:
        data["print"] = print_data(seal.mark)
    if seal.released:
        data["released"] = True
    return data


def parse_seal(raw: Any) -> Seal:
    return Seal(
        datetime.fromisoformat(raw["at"]).astimezone(UTC),
        tuple(map(str, raw.get("cause", ()))),
        parse_print(raw.get("print")),
        bool(raw.get("released", False)),
    )


def print_of(path: Path, sha256: str | None = None) -> Print | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    return Print(st.st_size, st.st_mtime_ns, sha256) if stat.S_ISREG(st.st_mode) else None


def same_file(path: Path, mark: Print, digest: Callable[[Path], str | None]) -> bool:
    """大小相同, 且修改时间相同或内容指纹相同."""
    found = print_of(path)
    if found is None or found.size != mark.size:
        return False
    return found.mtime_ns == mark.mtime_ns or (mark.sha256 is not None and digest(path) == mark.sha256)


def moved_here(path: Path, mark: Print, digest: Callable[[Path], str | None]) -> bool:
    """别处的文件是不是那一份挪过来的: 改名、移动不改修改时间; 时间不同的见 ``copy_here``."""
    found = print_of(path)
    if found is None or (found.size, found.mtime_ns) != (mark.size, mark.mtime_ns):
        return False
    return mark.sha256 is None or digest(path) == mark.sha256


def copy_here(path: Path, mark: Print, digest: Callable[[Path], str | None]) -> bool:
    """内容和那一份一样、修改时间不同: 可能是它在网盘、别的盘转了一圈, 也可能本来就是另一份, 认不准."""
    found = print_of(path)
    if found is None or found.size != mark.size or found.mtime_ns == mark.mtime_ns:
        return False
    return mark.sha256 is not None and digest(path) == mark.sha256


def marker_path(backup: Path) -> Path:
    return backup.with_name(backup.name + SEAL_SUFFIX)


def write_marker(backup: Path, seal: Seal) -> None:
    write_json(marker_path(backup), seal_data(seal))


def read_marker(marker: Path) -> Seal:
    """标记在就算封存, 里面读不懂只是少了细节. 读不了 (被别的程序占着) 抛 ``OSError``."""
    try:
        return parse_seal(json.loads(marker.read_text(encoding="utf-8")))
    except ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError:
        return Seal(_UNKNOWN_TIME)


def find_sidecars(data_dir: Path, folder: str, suffix: str) -> dict[str, Path]:
    """数据目录顶层与 ``<data_dir>/<folder>`` 下 (含回收文件夹) 的 ``<备份>.bak<suffix>``: ``{备份的相对路径: 标记}``."""
    found: dict[str, Path] = {}

    def add(path: Path) -> None:
        if path.name.endswith(".bak" + suffix):
            found[path.with_name(path.name.removesuffix(suffix)).relative_to(data_dir).as_posix()] = path

    try:
        with os.scandir(data_dir) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    add(Path(entry.path))
    except OSError:
        pass
    for parent, dirs, names in os.walk(data_dir / folder):
        dirs[:] = [d for d in dirs if not Path(parent, d).is_junction()]
        for name in names:
            add(Path(parent, name))
    return found


def find_markers(data_dir: Path, folder: str) -> tuple[dict[str, Seal], list[str]]:
    """``(全部封存标记, 这一刻读不了的标记)``."""
    found: dict[str, Seal] = {}
    unread: list[str] = []
    for rel, path in find_sidecars(data_dir, folder, SEAL_SUFFIX).items():
        try:
            found[rel] = read_marker(path)
        except FileNotFoundError:
            continue
        except OSError:
            unread.append(path.relative_to(data_dir).as_posix())
    return found, unread


def merge_markers(sealed: dict[str, Seal], markers: Mapping[str, Seal]) -> None:
    """标记里有、状态里没有的补进来 (状态里标了已移走的不改回)."""
    for rel, seal in markers.items():
        sealed.setdefault(rel, seal)
