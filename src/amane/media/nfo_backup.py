"""整理覆盖 NFO 前的备份, 以及按视频还原备份. 只动 NFO 文件, 不碰数据库.

``X.nfo.bak`` 是「那一份」备份, 只做一次. 备份已存在时, 现有 NFO 若是 Amane 写的就直接覆盖; 不是 Amane 写的 (用户后来又放了一份、改过)
又与备份内容不同, 覆盖会丢它: 先按内容哈希另存一份 ``X.nfo.<sha12>.bak``. 这个名字不以 ``.nfo.bak`` 结尾, ``is_nfo_backup`` /
``find_legacy_nfo`` 都认不出它. (fork) 还原会认它: 默认回到上一版.
"""

import hashlib
import os
import re
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import structlog

from ..library import fsops
from ..parsing.nfo_files import NFO_SUFFIX, is_nfo, is_nfo_backup, mirror_source_name, nfo_backup_path
from ..sources.safeopen import DatabaseUnavailable
from ..utils.settle import write_in_thread
from ..utils.threads import in_thread

logger = structlog.get_logger()

type AmaneOutputCheck = Callable[[Path, str], bool]
"""``(NFO 路径, 现有 NFO 的 sha256) -> 是不是 Amane 写出来的``; 由调用方按成果清单判定."""

_EXTRA_SHA_LENGTHS = (12, 16, 64)


class NfoBackupOutcome(StrEnum):
    NONE = "none"
    """没有现有 NFO, 什么也没做."""
    BACKED_UP = "backed_up"
    """改名成了 ``.nfo.bak`` (第一份备份)."""
    SKIPPED_OWN = "skipped_own"
    """现有 NFO 是 Amane 写的, 不建备份、直接覆盖."""
    SAME_AS_BACKUP = "same_as_backup"
    """已有的备份 (或同哈希的额外备份) 与现有 NFO 内容相同, 不另存."""
    EXTRA_BACKUP = "extra_backup"
    """已有备份但内容不同, 现有 NFO 另存成了 ``X.nfo.<sha>.bak``."""


def read_only_refusal(nfo_path: Path) -> str | None:
    """(fork, Q607) 只读的 NFO 一律不覆盖 (开着备份时改名顶替也不行, 只读挡不住改名): 返回写不了的原因, 可写或不存在为 ``None``.
    同步调用, 异步里用 ``nfo_read_only``."""
    if nfo_path.is_file() and not nfo_path.stat().st_mode & stat.S_IWRITE:
        return f"NFO 是只读的, 不覆盖: {nfo_path}"
    return None


@in_thread
def nfo_read_only(nfo_path: Path) -> str | None:
    """(fork) ``read_only_refusal`` 的线程版."""
    return read_only_refusal(nfo_path)


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    except OSError:
        return None


def _is_own(nfo_path: Path, content: bytes, sha: str, is_amane_output: AmaneOutputCheck | None) -> bool:
    if mirror_source_name(content) is not None:
        return True
    if is_amane_output is None:
        return False
    try:
        return is_amane_output(nfo_path, sha)
    except DatabaseUnavailable:
        return False  # 成果清单打不开: 宁可多备一份


@dataclass(frozen=True, slots=True)
class NfoBackup:
    """``backup_nfo`` 的结果: 做了什么, 以及现有 NFO 实际被挪到的路径 (没挪为 ``None``; 写入失败时据此挪回去)."""

    outcome: NfoBackupOutcome
    moved_to: Path | None = None


class NfoBackupError(RuntimeError):
    """完整哈希的备份名也被另一份内容占着 (不可能发生, 除非 SHA-256 碰撞)."""


@in_thread
def backup_nfo(
    nfo_path: Path, *, library_root: Path | None = None, is_amane_output: AmaneOutputCheck | None = None
) -> NfoBackup:
    """覆盖 ``nfo_path`` 之前保住旧内容, 返回做了什么与挪到了哪 (见 ``NfoBackup``).

    现有 NFO 读不出时抛 ``OSError``: 不能当作「没有 NFO」接着覆盖.
    """
    if not nfo_path.is_file():
        return NfoBackup(NfoBackupOutcome.NONE)
    content = nfo_path.read_bytes()
    sha = hashlib.sha256(content).hexdigest()
    backup = nfo_backup_path(nfo_path)
    if not backup.exists():
        if _is_own(nfo_path, content, sha, is_amane_output):
            return NfoBackup(NfoBackupOutcome.SKIPPED_OWN)
        fsops.move(nfo_path, backup, library_root=library_root, mover=fsops.rename)
        logger.info("nfo backed up", path=str(nfo_path), backup=str(backup))
        return NfoBackup(NfoBackupOutcome.BACKED_UP, backup)
    if _sha256(backup) == sha:
        return NfoBackup(NfoBackupOutcome.SAME_AS_BACKUP)
    if _is_own(nfo_path, content, sha, is_amane_output):
        return NfoBackup(NfoBackupOutcome.SKIPPED_OWN)
    for length in _EXTRA_SHA_LENGTHS:  # 同名文件已存在: 哈希相同就是同一份, 不同 (前缀撞了) 改用更长的哈希
        extra = nfo_path.with_name(f"{nfo_path.name}.{sha[:length]}{'.bak'}")
        if not extra.exists():
            fsops.move(nfo_path, extra, library_root=library_root, mover=fsops.rename)
            logger.info("nfo extra backup", path=str(nfo_path), backup=str(extra))
            return NfoBackup(NfoBackupOutcome.EXTRA_BACKUP, extra)
        if _sha256(extra) == sha:
            return NfoBackup(NfoBackupOutcome.SAME_AS_BACKUP)
    raise NfoBackupError("完整哈希的备份名也被另一份内容占着")  # pragma: no cover


@in_thread
def backup_existing_nfo(
    nfo_path: Path, *, library_root: Path | None = None, is_amane_output: AmaneOutputCheck | None = None
) -> NfoBackupOutcome:
    """``backup_nfo`` 只返回做了什么的版本."""
    return backup_nfo.sync(nfo_path, library_root=library_root, is_amane_output=is_amane_output).outcome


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
    UNREADABLE = "unreadable"
    """(fork) 视频所在目录读不出: 不知道有没有."""


def locate_beside_video(video_path: Path, same_name: Path, matches: Callable[[Path], bool]) -> Path | NfoLookup:
    """NFO 与备份共用的定位口径: 同名文件优先, 否则取视频所在目录里唯一的候选 (``matches`` 判定候选)."""
    if same_name.is_file():
        return same_name
    try:
        others = [p for p in video_path.parent.iterdir() if p.is_file() and matches(p)]
    except FileNotFoundError, NotADirectoryError:
        return NfoLookup.NONE
    except OSError:
        return NfoLookup.UNREADABLE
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
    if found is NfoLookup.UNREADABLE:  # (fork)
        return RestoreOutcome.FAILED
    if found is NfoLookup.NONE:
        return RestoreOutcome.NO_BACKUP
    return found


class NfoVersion(StrEnum):
    """(fork) 还原到哪一份. 备份的修改时间就是那一版写出的时间 (改名不改它)."""

    PREVIOUS = "previous"
    """内容和现在不同的备份里最新的一份."""
    ORIGINAL = "original"
    """``X.nfo.bak``: 改写之前最早的那份."""


@dataclass(frozen=True, slots=True)
class _Choices:
    target: Path
    previous: Path
    original: Path

    def pick(self, version: NfoVersion) -> Path:
        return self.original if version is NfoVersion.ORIGINAL else self.previous


def _write_times(paths: list[Path]) -> dict[Path, float]:
    """(fork) 各备份的写出时间; 列出之后已被删掉的不算."""
    times: dict[Path, float] = {}
    for path in paths:
        with suppress(FileNotFoundError):
            times[path] = path.stat().st_mtime
    return times


def _choices(video_path: Path) -> _Choices | RestoreOutcome:
    found = _find_backup(video_path)
    if isinstance(found, RestoreOutcome) and found is not RestoreOutcome.NO_BACKUP:
        return found
    first = found if isinstance(found, Path) else None
    target = video_path.with_suffix(NFO_SUFFIX) if first is None else first.with_name(first.name[: -len(".bak")])
    extra_name = re.compile(re.escape(target.name) + r"\.(?:[0-9a-f]{12}|[0-9a-f]{16}|[0-9a-f]{64})\.bak")
    try:
        extras = [p for p in video_path.parent.iterdir() if extra_name.fullmatch(p.name) and p.is_file()]
        listed = extras if first is None else [first, *extras]
        current = _sha256(target)
        same = {p for p in listed if current is not None and _sha256(p) == current}
        times = _write_times(listed)  # 算完哈希再读时间: 这中间被删掉的不会被选中
    except FileNotFoundError, NotADirectoryError:
        return RestoreOutcome.NO_BACKUP
    except OSError:
        return RestoreOutcome.FAILED
    backups = sorted((p for p in extras if p in times), key=lambda p: (times[p], p.name))
    if first is not None and first in times:
        backups.insert(0, first)
    if not backups:
        return RestoreOutcome.NO_BACKUP
    different = [p for p in backups if p not in same] or backups
    previous = max(reversed(different), key=times.__getitem__)
    return _Choices(target=target, previous=previous, original=backups[0])


@in_thread
def nfo_backup_times(video_path: Path) -> dict[NfoVersion, float] | None:
    """(fork) 两个选项各是什么时候写的 (时间戳); 没有可还原的备份返回 ``None``. 只读."""
    found = _choices(video_path)
    if isinstance(found, RestoreOutcome):
        return None
    try:
        return {version: found.pick(version).stat().st_mtime for version in NfoVersion}
    except OSError:
        return None


def _put_back(moved: Path, original: Path, library_root: Path | None) -> None:
    """(fork) 还原失败时把挪走的放回原处; 原处已有东西就不覆盖."""
    if not os.path.lexists(moved) or os.path.lexists(original):
        return
    try:
        fsops.move(moved, original, library_root=library_root, mover=fsops.rename)
    except OSError as exc:
        logger.error("nfo restore rollback failed", left_at=str(moved), original=str(original), error=str(exc))


@write_in_thread
def restore_nfo_backup(
    video_path: Path, *, library_root: Path | None = None, version: NfoVersion = NfoVersion.PREVIOUS
) -> RestoreOutcome:
    """把视频旁的备份改回 NFO, 现有的同名 NFO 挪进回收目录.

    (fork) 备份挪不过来时把刚挪走的现有 NFO 放回原处. 不先经暂存名: 多一跳会让成果清单的来源链每还原一次长一截.

    同名备份 (``{视频名}.nfo.bak``) 优先; 没有时取目录中唯一的备份, 覆盖 ``movie.nfo`` 一类非同名原件.
    (fork) 改写过多次时默认回到上一版, ``version`` 选 ``original`` 回到最早那份.
    """
    choices = _choices(video_path)
    if isinstance(choices, RestoreOutcome):
        return choices
    found, target = choices.pick(version), choices.target
    gone: Path | None = None
    try:
        gone = fsops.remove(target, library_root=library_root, missing_ok=True)
        fsops.move(found, target, library_root=library_root, mover=fsops.rename)
    except OSError as exc:
        logger.warning("nfo restore failed", backup=str(found), error=str(exc))
        if gone is not None:
            _put_back(gone, target, library_root)
        return RestoreOutcome.FAILED
    logger.info("nfo restored", path=str(target), backup=found.name)
    return RestoreOutcome.RESTORED
