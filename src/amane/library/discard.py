"""弃置影片的文件侧: 压缩包位置、预检、打包与校验、暂存与放回. 不碰数据库, 同步实现, 调用方放进线程池.

安全不变量 (任何一条不满足都不得动原文件):

- rar 只读源文件 (不带 ``-df``), 先写到同目录的唯一临时名, 校验全部通过后才改成正式名.
- 校验 = ``rar t`` 退出码 0 + 列表里的文件名与字节数逐个等于源文件 + 打包期间源文件的大小与修改时间没变.
- 目标 rar 已存在一律失败, 不覆盖, 不追加.
- 原文件的移走分两步: 先在原目录里改成唯一的暂存名 (整批要么全部成功, 要么全部放回, 同时验证文件没被占用),
  数据库写好之后才真正删除暂存文件.
"""

from __future__ import annotations

import os
import shutil
import stat
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import structlog

from ..utils.path import nfc_path, path_is_under, resolved_path
from . import fsops
from .rar import RarCancelled, RarError, RarTool, nfc
from .rules import is_in_reserved_dir

logger = structlog.get_logger()

RAR_SUFFIX = ".rar"
STAGE_MARK = ".amane-discard-"
"""暂存名 ``<原文件名>.amane-discard-<随机串>``; 不是媒体扩展名, 扫描与监控不会把它当成视频."""
RESTORE_DIRNAME_PREFIX = ".amane-restore-"

_MIN_FREE_RATIO = 1.05
_BASE_TIMEOUT_SECONDS = 600.0
_ASSUMED_THROUGHPUT = 4 * 1024 * 1024
"""按每秒 4 MiB 估打包耗时, 外加固定余量: 超时只是兜底, 不能误杀慢速网盘上的大文件."""
_REPARSE_POINT_ATTRIBUTE: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


class DiscardError(Exception):
    """弃置 / 撤销中的可预期失败; 文字面向用户, 会写进任务错误信息."""


class ArchiveState(StrEnum):
    """压缩包现在的状态. 判不出来 (盘符不在、共享断开) 不能当成缺失: 缺失会让用户只清状态, 记录一丢压缩包就没人指向了."""

    PRESENT = "present"
    MISSING = "missing"
    UNREACHABLE = "unreachable"


def archive_state(archive_path: str, archive_root: str) -> ArchiveState:
    """压缩包在不在; 同步, 调用方放进线程.

    找不到文件时, 先确认等待上传文件夹 (``archive_root``) 和压缩包路径的盘符 / 共享根都能访问, 任一不能访问
    (含 ``archive_root`` 没设置) 就是 ``UNREACHABLE``, 只有这些都正常而文件不在才算 ``MISSING``.
    """
    path = Path(archive_path)
    try:
        if path.is_file():
            return ArchiveState.PRESENT
        if not archive_root or not Path(archive_root).is_dir():
            return ArchiveState.UNREACHABLE
        if path.anchor and not Path(path.anchor).is_dir():
            return ArchiveState.UNREACHABLE
    except OSError:
        return ArchiveState.UNREACHABLE
    return ArchiveState.MISSING


@dataclass(frozen=True, slots=True)
class SourceFile:
    """一个视频与它的外挂字幕."""

    library_id: int
    library_root: Path
    video: Path
    subtitles: tuple[Path, ...] = ()

    @property
    def members(self) -> tuple[Path, ...]:
        return (self.video, *self.subtitles)


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    """打包前记下的文件状态, 用于确认打包期间没有被改动."""

    size: int
    mtime_ns: int


@dataclass(slots=True)
class PackPlan:
    """一个视频的打包计划: 正式 rar 位置、临时名与源文件快照."""

    source: SourceFile
    archive: Path
    partial: Path
    snapshots: dict[Path, FileSnapshot]
    created_dirs: list[Path] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        return sum(snapshot.size for snapshot in self.snapshots.values())


def is_link(path: Path) -> bool:
    """符号链接或 Windows 的 reparse point (junction / 云盘占位符等): 都不当普通文件处理."""
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT_ATTRIBUTE)


def snapshot_of(path: Path) -> FileSnapshot:
    info = path.stat()
    return FileSnapshot(size=info.st_size, mtime_ns=info.st_mtime_ns)


# ---- 等待上传文件夹与压缩包位置


def check_archive_root(archive_root: str, library_roots: Sequence[Path]) -> Path:
    """校验等待上传文件夹并返回它; 不满足抛 ``DiscardError``.

    必须是绝对路径、已存在的目录, 不能在任何媒体库之内 (含库根本身), 也不能把媒体库包在里面 —
    字面路径与真实路径两种写法都比较.
    """
    if not archive_root.strip():
        raise DiscardError("尚未设置等待上传文件夹 (设置 → 弃置 → archive_root)")
    root = Path(archive_root)
    if not root.is_absolute():
        raise DiscardError(f"等待上传文件夹必须是绝对路径: {archive_root}")
    ensure_outside_libraries(root, library_roots)
    if not root.is_dir():
        raise DiscardError(f"等待上传文件夹不存在或不是目录, 请先创建: {archive_root}")
    return root


def ensure_outside_libraries(archive_root: Path, library_roots: Sequence[Path]) -> None:
    """``archive_root`` 与任何库根都不相含 (不要求目录存在)."""
    real_root = resolved_path(archive_root)
    for library_root in library_roots:
        real_library = resolved_path(library_root)
        for root, library in ((archive_root, library_root), (real_root, real_library)):
            if path_is_under(root, library):
                raise DiscardError(f"等待上传文件夹不能在媒体库之内: {library_root}")
            if path_is_under(library, root):
                raise DiscardError(f"等待上传文件夹不能把媒体库包在里面: {library_root}")


def plan_archive_path(video: Path, library_root: Path, archive_root: Path) -> Path:
    """视频的 rar 应放的位置 (含文件名), 返回值在 ``archive_root`` 的字面路径之下.

    令 A 为 ``archive_root`` 的父目录, D 为视频所在目录 (均取真实路径比较): D 在 A 之下时放
    ``archive_root / D 相对 A 的路径``, 否则放 ``archive_root / 库目录名 / D 相对库根的路径``.
    """
    parent_real = resolved_path(video.parent)
    anchor = resolved_path(archive_root).parent
    if path_is_under(parent_real, anchor):
        relative = Path(os.path.relpath(parent_real, anchor))
    else:
        library_real = resolved_path(library_root)
        if not path_is_under(parent_real, library_real):
            raise DiscardError(f"视频不在媒体库内: {video}")
        name = library_root.name or library_real.name or "library"
        relative = Path(name) / os.path.relpath(parent_real, library_real)
    target_dir = archive_root / relative
    if ".." in target_dir.relative_to(archive_root).parts:
        raise DiscardError(f"压缩包位置越出等待上传文件夹: {target_dir}")
    return target_dir / f"{video.stem}{RAR_SUFFIX}"


def _within(path: Path, root: Path) -> bool:
    return path_is_under(resolved_path(path), resolved_path(root))


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def required_free_bytes(total: int, recovery_percent: int) -> int:
    """打包前要求的剩余空间: 源文件总大小乘以余量; 恢复记录占比高时余量跟着加大."""
    ratio = max(_MIN_FREE_RATIO, 1 + recovery_percent / 100 + 0.02)
    return int(total * ratio)


# ---- 预检与打包


def precheck_sources(sources: Sequence[SourceFile], archive_root: Path, recovery_percent: int) -> list[PackPlan]:
    """全部视频的预检与计划; 任何一项不满足抛 ``DiscardError``, 此时没有写过任何东西."""
    plans: list[PackPlan] = []
    seen: dict[str, Path] = {}
    for source in sources:
        snapshots: dict[Path, FileSnapshot] = {}
        for member in source.members:
            if is_in_reserved_dir(member):
                raise DiscardError(f"文件在保留目录里, 不处理: {member}")
            if member.suffix.lower() == ".strm":
                raise DiscardError(f"不处理 .strm 指针文件: {member}")
            if is_link(member):
                raise DiscardError(f"不处理链接 (符号链接或重解析点): {member}")
            if not member.is_file():
                raise DiscardError(f"文件不在磁盘上: {member}")
            if not _within(member, source.library_root):
                raise DiscardError(f"文件的真实位置在媒体库之外: {member}")
            snapshots[member] = snapshot_of(member)
        archive = plan_archive_path(source.video, source.library_root, archive_root)
        key = nfc_path(os.path.normcase(str(archive)))
        if key in seen:
            raise DiscardError(f"两个视频会打成同一个压缩包 ({archive}), 请先处理同名文件: {source.video}")
        seen[key] = source.video
        if os.path.lexists(archive):
            raise DiscardError(
                f"压缩包已存在, 不覆盖: {archive}. 可能是上次弃置后撤销留下的, 请先把它移走或删除, 再重新弃置"
            )
        partial = archive.with_name(f".{archive.stem}.{uuid.uuid4().hex[:8]}.partial{RAR_SUFFIX}")
        plans.append(PackPlan(source=source, archive=archive, partial=partial, snapshots=snapshots))
    total = sum(plan.total_size for plan in plans)
    needed = required_free_bytes(total, recovery_percent)
    free = shutil.disk_usage(_nearest_existing(archive_root)).free
    if free < needed:
        raise DiscardError(f"等待上传文件夹所在磁盘空间不足: 需要约 {needed} 字节, 剩余 {free} 字节")
    return plans


def _make_target_dir(plan: PackPlan, archive_root: Path) -> None:
    """建压缩包所在目录 (逐级, 记下新建的以便失败时清理), 并确认真实位置仍在等待上传文件夹内."""
    missing: list[Path] = []
    current = plan.archive.parent
    while not current.exists() and current != archive_root and current != current.parent:
        missing.append(current)
        current = current.parent
    for level in reversed(missing):
        level.mkdir()
        plan.created_dirs.append(level)
    if not plan.archive.parent.is_dir() or not _within(plan.archive.parent, archive_root):
        raise DiscardError(f"压缩包位置的真实路径越出等待上传文件夹: {plan.archive.parent}")


def pack_timeout(plan: PackPlan) -> float:
    return _BASE_TIMEOUT_SECONDS + plan.total_size / _ASSUMED_THROUGHPUT


def pack_and_verify(
    plan: PackPlan,
    archive_root: Path,
    tool: RarTool,
    *,
    cancel: threading.Event,
    log: Callable[[str], None],
) -> None:
    """打包到临时名并校验; 成功时临时 rar 就绪, 失败时已清掉临时 rar (抛 ``DiscardError``). 源文件始终不动."""
    try:
        _make_target_dir(plan, archive_root)
        timeout = pack_timeout(plan)
        tool.pack(plan.partial, plan.source.members, cancel=cancel, timeout=timeout)
        log(f"已打包: {plan.archive.name}")
        tool.test(plan.partial, cancel=cancel, timeout=timeout)
        log("rar t 校验通过")
        entries = tool.list_entries(plan.partial, cancel=cancel, timeout=timeout)
        verify_entries(plan, [(entry.name, entry.size) for entry in entries])
        log("包内文件名与字节数与原文件一致")
        verify_sources_unchanged(plan)
    except RarCancelled:
        discard_partial(plan)
        raise
    except (RarError, DiscardError, OSError) as exc:
        discard_partial(plan)
        if isinstance(exc, DiscardError):
            raise
        raise DiscardError(f"{plan.source.video.name}: {exc}") from exc


def verify_entries(plan: PackPlan, listed: Sequence[tuple[str, int]]) -> None:
    """压缩包里恰好是这些文件: 文件名与字节数逐个相等, 不多不少."""
    expected = {nfc(member.name): plan.snapshots[member].size for member in plan.source.members}
    actual: dict[str, int] = {}
    for name, size in listed:
        if name in actual:
            raise DiscardError(f"压缩包里的文件名重复: {name}")
        actual[name] = size
    if actual.keys() != expected.keys():
        raise DiscardError(f"压缩包内容与原文件不符: 应有 {sorted(expected)}, 实有 {sorted(actual)}")
    for name, size in expected.items():
        if actual[name] != size:
            raise DiscardError(f"压缩包里 {name} 的字节数 {actual[name]} 与原文件 {size} 不符")


def verify_sources_unchanged(plan: PackPlan) -> None:
    """源文件的大小与修改时间仍是打包前的样子; 变了说明打包期间被改动, 压缩包不能代表它."""
    for member, before in plan.snapshots.items():
        try:
            now = snapshot_of(member)
        except OSError as exc:
            raise DiscardError(f"打包期间无法读取原文件 {member}: {exc}") from exc
        if now != before:
            raise DiscardError(f"打包期间原文件被改动, 已放弃: {member}")


def discard_partial(plan: PackPlan) -> None:
    """删掉本次留下的临时 rar (名字带随机串, 只会是本次建的)."""
    try:
        plan.partial.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("discard partial archive cleanup failed", path=str(plan.partial), error=str(exc))


def prune_created_dirs(plan: PackPlan) -> None:
    for directory in reversed(plan.created_dirs):
        try:
            directory.rmdir()
        except OSError:
            break
    plan.created_dirs.clear()


def finalize_archives(plans: Sequence[PackPlan]) -> None:
    """把全部临时 rar 改成正式名 (绝不覆盖); 中途失败时撤掉已改名的与剩下的临时文件, 抛 ``DiscardError``."""
    done: list[PackPlan] = []
    try:
        for plan in plans:
            fsops.raw_move(plan.partial, plan.archive)
            done.append(plan)
    except OSError as exc:
        for plan in done:
            try:
                plan.archive.unlink()
            except OSError as undo_exc:
                logger.warning("discard archive rollback failed", path=str(plan.archive), error=str(undo_exc))
        discard_all(plans)
        raise DiscardError(f"压缩包改成正式名失败 ({exc}), 已全部撤掉, 原文件未动") from exc


def discard_all(plans: Sequence[PackPlan]) -> None:
    """撤掉全部临时 rar, 再清掉本次新建的空目录 (后建的先清, 共用的上级目录这样才删得掉)."""
    for plan in plans:
        discard_partial(plan)
    for plan in reversed(plans):
        prune_created_dirs(plan)


def remove_archives(plans: Sequence[PackPlan]) -> None:
    """撤掉本次生成的正式 rar (只用于后续步骤失败时回退)."""
    for plan in plans:
        try:
            plan.archive.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("discard archive removal failed", path=str(plan.archive), error=str(exc))
        prune_created_dirs(plan)


# ---- 暂存与删除原文件 (经 fsops, 测试模式下可撤回)


def stage_name(path: Path) -> Path:
    return path.with_name(f"{path.name}{STAGE_MARK}{uuid.uuid4().hex[:8]}")


def stage_sources(plans: Sequence[PackPlan]) -> list[tuple[Path, Path]]:
    """把全部源文件在原目录里改成暂存名; 返回 (原路径, 暂存路径). 任何一个失败则全部放回并抛 ``DiscardError``.

    改名要求文件没被别的程序占用 (Windows 上占用中的文件改不了名), 同时让整批失败是可逆的.
    """
    staged: list[tuple[Path, Path]] = []
    try:
        for plan in plans:
            library_root = plan.source.library_root
            for member in plan.source.members:
                target = stage_name(member)
                fsops.move(member, target, library_root=library_root, mover=fsops.raw_move)
                staged.append((member, target))
    except OSError as exc:
        unstage(staged, plans)
        raise DiscardError(f"原文件无法移走 (可能被别的程序占用), 已全部放回: {exc}") from exc
    return staged


def library_root_of(path: Path, plans: Sequence[PackPlan]) -> Path | None:
    for plan in plans:
        if path in plan.source.members:
            return plan.source.library_root
    return None


def unstage(staged: Sequence[tuple[Path, Path]], plans: Sequence[PackPlan]) -> list[Path]:
    """把暂存文件放回原名; 返回放不回去的暂存路径 (原位又被占了等)."""
    stuck: list[Path] = []
    for original, temp in reversed(staged):
        try:
            fsops.move(temp, original, library_root=library_root_of(original, plans), mover=fsops.raw_move)
        except OSError as exc:
            logger.error("discard unstage failed", staged=str(temp), original=str(original), error=str(exc))
            stuck.append(temp)
    return stuck


def delete_staged(staged: Sequence[tuple[Path, Path]], plans: Sequence[PackPlan]) -> list[str]:
    """真正删除暂存文件 (测试模式下挪进存放处); 返回没删掉的说明. 删不掉不影响已落库的结果, 文件仍在暂存名下."""
    problems: list[str] = []
    for original, temp in staged:
        try:
            fsops.remove(temp, library_root=library_root_of(original, plans))
        except OSError as exc:
            problems.append(f"{temp}: {exc}")
    return problems


# ---- 撤销: 解压到等待上传文件夹下的临时目录, 核对后放回


def extract_for_restore(
    archive: Path,
    members: Sequence[tuple[str, int]],
    tool: RarTool,
    *,
    cancel: threading.Event,
    log: Callable[[str], None],
    probe: Sequence[RarTool] = (),
) -> Path:
    """校验 (``rar t``) 并解压 ``archive`` 到它所在目录 (等待上传文件夹内) 下新建的临时目录, 核对内容与记录一致后返回该目录.

    ``probe`` 非空时 (旧记录不知道密码) 按顺序用其中每个工具做 ``rar t``, 第一个通过的用来解压, 全不通过则失败.
    失败时临时目录整个删掉 (是本次新建的), 抛 ``DiscardError``.
    """
    if not archive.is_file():
        raise DiscardError(f"压缩包不存在: {archive}")
    temp = archive.parent / f"{RESTORE_DIRNAME_PREFIX}{uuid.uuid4().hex[:8]}"
    temp.mkdir()
    try:
        timeout = _BASE_TIMEOUT_SECONDS + sum(size for _, size in members) / _ASSUMED_THROUGHPUT
        if probe:
            tool = _first_passing_tool(archive, probe, cancel=cancel, timeout=timeout)
        else:
            tool.test(archive, cancel=cancel, timeout=timeout)
        log("rar t 校验通过")
        tool.extract(archive, temp, cancel=cancel, timeout=timeout)
        log("已解压到临时目录")
        verify_extracted(temp, members)
    except (RarError, DiscardError, OSError) as exc:
        remove_restore_dir(temp)
        if isinstance(exc, DiscardError):
            raise
        raise DiscardError(f"{archive.name}: {exc}") from exc
    except BaseException:
        remove_restore_dir(temp)
        raise
    return temp


def _first_passing_tool(archive: Path, tools: Sequence[RarTool], *, cancel: threading.Event, timeout: float) -> RarTool:
    """依次对 ``archive`` 做 ``rar t``, 返回第一个通过的工具; 都不通过抛 ``DiscardError`` (不带密码)."""
    for candidate in tools:
        try:
            candidate.test(archive, cancel=cancel, timeout=timeout)
        except RarCancelled:
            raise
        except RarError:
            continue
        return candidate
    raise DiscardError(
        f"{archive.name}: 设置里的当前密码、历史密码与空密码都打不开这个压缩包 (旧记录没有密码指纹); "
        "请把打包时的密码填回 rar 密码后重试"
    )


def verify_extracted(temp: Path, members: Sequence[tuple[str, int]]) -> None:
    """临时目录里恰好是记录里的文件, 字节数相等."""
    found = {nfc(child.name): child.stat().st_size for child in temp.iterdir() if child.is_file()}
    entries = list(temp.iterdir())
    if len(entries) != len(found):
        raise DiscardError("解压出了记录之外的内容 (子目录?), 已放弃")
    expected = {nfc(name): size for name, size in members}
    if found.keys() != expected.keys():
        raise DiscardError(f"解压内容与记录不符: 应有 {sorted(expected)}, 实有 {sorted(found)}")
    for name, size in expected.items():
        if found[name] != size:
            raise DiscardError(f"解压出的 {name} 字节数 {found[name]} 与记录 {size} 不符")


def remove_restore_dir(temp: Path) -> None:
    """删除撤销用的临时目录; 只动名字带本模块前缀、不是链接的目录."""
    if temp.name.startswith(RESTORE_DIRNAME_PREFIX) and not is_link(temp):
        shutil.rmtree(temp, ignore_errors=True)


def place_back(moves: Sequence[tuple[Path, Path]], library_roots: Sequence[Path]) -> None:
    """把解压出的文件放回原位 (绝不覆盖); 中途失败时已放回的退回原处并抛 ``DiscardError``.

    ``moves`` 是 (解压出的文件, 原路径); 开始前先确认全部原位都空着、原目录都在.
    """
    for _, target in moves:
        if os.path.lexists(target):
            raise DiscardError(f"原位置已被占用, 不覆盖: {target}")
        if not target.parent.is_dir():
            raise DiscardError(f"原目录不存在: {target.parent}")
    placed: list[tuple[Path, Path]] = []
    try:
        for source, target in moves:
            fsops.move(source, target, library_root=_root_for(target, library_roots), mover=fsops.raw_move)
            placed.append((source, target))
    except OSError as exc:
        for source, target in reversed(placed):
            try:
                fsops.move(target, source, library_root=_root_for(target, library_roots), mover=fsops.raw_move)
            except OSError as undo_exc:
                logger.error("discard restore rollback failed", path=str(target), error=str(undo_exc))
        raise DiscardError(f"放回原位置失败, 已退回: {exc}") from exc


def _root_for(path: Path, library_roots: Sequence[Path]) -> Path | None:
    for root in library_roots:
        if path_is_under(path, root):
            return root
    return None
