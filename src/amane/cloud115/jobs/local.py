"""取回的影片放进本机文件夹: ``<用户设的文件夹>/<番号>/``. 都是同步函数, 由调用方放进线程.

字幕先放、视频最后放: 片库看到视频时字幕已经在了. 从不覆盖; 上次放到一半的接着放.
"""

from __future__ import annotations

import errno
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115JobProblem
from ...library import fsops
from ...library.discard_pack import safe_name
from ...library.pack_io import MEDIA_NAME, SUMS_NAME, sha1_of
from ...parsing import parse_file_info
from ..classify import Cloud115Category, match_key
from ..parts import Named, base_stem, folder_parts, is_fix, part_label
from ..repack.inspect import MANIFEST_NAME, MD5_NAME
from ..stops import KEEP_FREE
from .records import JobTrouble

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..classify import Classifier
    from .records import JobFile

_LISTINGS = frozenset(name.casefold() for name in (SUMS_NAME, MD5_NAME, MANIFEST_NAME, MEDIA_NAME))
_GB = 1024**3


@dataclass(frozen=True, slots=True)
class Placed:
    """要放的一个文件."""

    source: Path
    name: PurePosixPath
    """在番号文件夹里的相对位置."""
    category: Cloud115Category
    size: int
    sha1: str


def film_folder(root: Path, number: str, variant: str, place: str = "") -> Path:
    """``place``: 多分一层的来源文件夹名."""
    name = f"{number.upper()} [{safe_name(variant)}]" if variant else number.upper()
    return (root / safe_name(place) if place else root) / safe_name(name)


def check_room(root: Path, work: Path, size: int) -> None:
    """放得下才开始下载. 和临时文件夹在同一个硬盘上时只是改名, 不另外占地方."""
    if work.parent.is_dir() and work.parent.stat().st_dev == root.stat().st_dev:
        return
    free = shutil.disk_usage(root).free
    if free - size < KEEP_FREE:
        raise JobTrouble(
            Cloud115JobProblem.NO_SPACE,
            f"{root} 只剩 {free / _GB:.0f} GB, 这部片有 {size / _GB:.0f} GB, 还要留出 {KEEP_FREE // _GB} GB",
        )


def film_files(
    files: Path, number: str, cd: int | None, classifier: Classifier, cancel: threading.Event
) -> list[Placed]:
    """解开的一份 (``files``) 里要放的文件: 垃圾与我们打包时附的清单不要, 只有一层外壳的文件夹去掉.

    视频文件名认不出这个番号时改成番号 (片库按文件名认片), 同名的字幕一起改.
    """
    found: list[tuple[Path, PurePosixPath, Cloud115Category]] = []
    for path in sorted(item for item in files.rglob("*") if item.is_file()):
        name = PurePosixPath(path.relative_to(files).as_posix())
        category = classifier.classify(path.name, path.stat().st_size, is_dir=False)
        if category is Cloud115Category.JUNK or name.as_posix().casefold() in _LISTINGS:
            continue
        found.append((path, name, category))
    shell = _shell([name for _, name, _ in found])
    renames = _renames([name for _, name, category in found if category is Cloud115Category.VIDEO], number, cd)
    return [
        Placed(
            path,
            _renamed(name, renames).relative_to(shell),
            category,
            path.stat().st_size,
            sha1_of(path, cancel).upper(),
        )
        for path, name, category in found
    ]


def _shell(names: Sequence[PurePosixPath]) -> PurePosixPath:
    """所有文件都在里面的那几层文件夹."""
    shared = PurePosixPath()
    if not names:
        return shared
    for parts in zip(*(name.parent.parts for name in names), strict=False):
        if len(set(parts)) > 1:
            break
        shared /= parts[0]
    return shared


def _renames(videos: Sequence[PurePosixPath], number: str, cd: int | None) -> dict[PurePosixPath, str]:
    """要改名的视频 (去掉扩展名的路径) → 新名字."""
    key = match_key(number)
    unknown = [name for name in videos if match_key(parse_file_info(text=name.stem).number or "") != key]
    label = part_label(cd)
    base = number.upper() + (f"-{label}" if label else "")
    if len(videos) == 1:
        # ``_1``、``A`` 这类片库认不出是第几段: 取回以后改成认得出的名字, 几段才不会混在一起.
        plain = [name for name in videos if cd and parse_file_info(text=name.stem).cd != cd]
        return {name.with_suffix(""): f"{base}-FIX" if is_fix(name.name) else base for name in [*unknown, *plain]}
    # 一包几个视频: 按同一套分集规则认得出的改成片库认得的名字; 认不出番号的附带视频只补番号, 不套分集号.
    renames = {name.with_suffix(""): f"{number.upper()} {name.stem}" for name in unknown}
    folders: dict[PurePosixPath, list[PurePosixPath]] = {}
    for name in videos:
        if name not in unknown:
            folders.setdefault(name.parent, []).append(name)
    for members in folders.values():
        found = folder_parts(
            [Named(str(name), name.name, parse_file_info(text=base_stem(name.name)).number) for name in members]
        )
        for name in members:
            part = found[str(name)]
            if part is not None and parse_file_info(text=name.stem).cd != part:
                fix = "-FIX" if is_fix(name.name) else ""
                renames[name.with_suffix("")] = f"{number.upper()}-{part_label(part)}{fix}"
    return renames


def _renamed(name: PurePosixPath, renames: dict[PurePosixPath, str]) -> PurePosixPath:
    for old, new in renames.items():
        if name.parent == old.parent and name.name.startswith(f"{old.name}."):
            return name.with_name(new + name.name.removeprefix(old.name))
    return name


_ORDER = {Cloud115Category.SUBTITLE: 0, Cloud115Category.VIDEO: 2}


def targets_of(files: Sequence[Placed], folder: Path) -> list[Path]:
    """各文件要放的位置, 与 ``files`` 同序."""
    targets = [folder.joinpath(*item.name.parts) for item in files]
    if len({str(target).casefold() for target in targets}) < len(targets):
        raise JobTrouble(Cloud115JobProblem.TARGET_TAKEN, "取回的几份里有同名的文件, 请分开取回")
    return targets


def place(files: Sequence[Placed], targets: Sequence[Path], *, cancel: threading.Event) -> None:
    """全部看过没有冲突才开始放."""
    present = [_same_file(item, target, cancel) for item, target in zip(files, targets, strict=True)]
    todo = [index for index, there in enumerate(present) if not there]
    for index in sorted(todo, key=lambda index: _ORDER.get(files[index].category, 1)):
        if cancel.is_set():
            raise InterruptedError("放到本机文件夹时已停下")
        source, target = files[index].source, targets[index]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fsops.part_path(target).unlink(missing_ok=True)  # 上次放到一半留下的
            fsops.staged_move(source, target)
        except PermissionError:  # (fork) 被占用或没权限: 过一会再试 (``JobService._file_busy``)
            raise
        except OSError as exc:
            problem = Cloud115JobProblem.NO_SPACE if exc.errno == errno.ENOSPC else Cloud115JobProblem.NO_FOLDER
            raise JobTrouble(problem, f"放不到 {target}: {exc}") from exc


def all_there(files: Sequence[JobFile]) -> bool:
    """记下的文件都在本机, 大小也对."""

    def there(item: JobFile) -> bool:
        path = Path(item.local_path or "")
        return path.is_file() and path.stat().st_size == item.size

    return bool(files) and all(there(item) for item in files)


def _same_file(item: Placed, target: Path, cancel: threading.Event) -> bool:
    if not target.exists():
        return False
    same_size = target.is_file() and target.stat().st_size == item.size
    if same_size and sha1_of(target, cancel).upper() == item.sha1:
        return True
    raise JobTrouble(Cloud115JobProblem.TARGET_TAKEN, f"{target} 已经有了, 内容不一样, 没有覆盖")
