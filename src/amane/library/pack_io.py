"""(fork) 写一个 rar 包与解一个 rar 包的同步核心; 不知道弃置、数据库与钥匙表 (那些在 ``media/packs.py``).

写: ``draft_pack`` -> ``write_draft`` (打到同目录临时名并核对) -> ``place_drafts`` (一起改成正式名, 绝不覆盖); 任何时候都能
``drop_drafts`` 撤掉. 源文件始终不动. 每个包里都带一份 ``SHA1SUMS``, 每行 ``<SHA-1 大写> <字节数> <包内文件名>`` (UTF-8, LF);
解的时候 (``extract_pack``) 按它逐个核对内容再删掉它; 早于这份清单的旧包照旧只靠 ``rar t``, 是不是旧包由调用方按登记说
(``require_sums``). 弃置的包只平铺文件; 给了 ``PackDraft.tree`` 的 (网盘原档) 带子文件夹, 解的时候照原样恢复. 出错抛 ``RarError`` (取消时是 ``RarCancelled``) 或 ``OSError``, 信息里没有密码.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from unicodedata import category

import structlog

from .. import task_issues  # (fork)
from ..concurrency import stall  # (fork, Q425)
from ..db.discard import PackFile
from ..utils.path import path_is_under, resolved_path
from . import fsops, outputs
from .rar import RarCancelled, RarEntry, RarError, RarTool, nfc

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Sequence

logger = structlog.get_logger()

SUMS_NAME = "SHA1SUMS"
MEDIA_NAME = "amane-mediainfo.txt"
"""各个视频的媒体信息: 不解开整个视频就能知道编码、码率、帧率与音轨."""
type PackMember = tuple[str, bytes | Path]
"""``(包内文件名, 内容或来源文件)``."""

_BASE_TIMEOUT = 600.0
_THROUGHPUT = 4 * 1024 * 1024
"""每个 rar 步骤的超时按这个速度估, 宁长勿短: 目标常是网络盘."""
_CHUNK = 4 * 1024 * 1024
_UNLISTABLE = frozenset({"Cc", "Cs", "Zl", "Zp"})
"""文件名里不收的字符 (Unicode 类别): 控制字符 (含换行、U+0085)、孤立代理、行分隔符、段分隔符. 全角空格等照收."""


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    """打包前记下的文件状态, 用于确认打包期间没有被改动."""

    size: int
    mtime_ns: int


def snapshot_of(path: Path) -> FileSnapshot:
    with stall.watched(path):  # (fork, Q425)
        info = path.stat()
    return FileSnapshot(size=info.st_size, mtime_ns=info.st_mtime_ns)


@dataclass(slots=True)
class PackDraft:
    """一个正在写的包."""

    path: Path
    members: tuple[PackMember, ...]
    root: Path | None
    """给了就确认 ``path`` 所在目录的真实位置仍在它之内 (新建目录之后再判, 防止经链接写到外面)."""
    in_ledger: bool
    """新建与撤掉要不要记进测试模式的账本."""
    tree: Path | None
    """给了就保留文件夹: 包内文件名是相对它的路径 (``/`` 分隔), 来源文件都在那个位置. 现写的内容打包期间也放在里面."""
    partial: Path
    snapshots: dict[Path, FileSnapshot]
    created_dirs: list[Path] = field(default_factory=list)
    placed: bool = False

    @property
    def total_size(self) -> int:
        inline = sum(len(source) for _, source in self.members if isinstance(source, bytes))
        return inline + sum(snapshot.size for snapshot in self.snapshots.values())


def rar_timeout(size: int) -> float:
    return _BASE_TIMEOUT + size / _THROUGHPUT


def _usable(name: str, *, nested: bool) -> bool:
    parts = name.split("/") if nested else [name]
    return all(
        part not in ("", ".", "..") and Path(part).name == part and not any(category(ch) in _UNLISTABLE for ch in part)
        for part in parts
    )


def draft_pack(
    path: Path,
    members: Sequence[PackMember],
    *,
    root: Path | None = None,
    in_ledger: bool = False,
    tree: Path | None = None,
) -> PackDraft:
    """要写的一个包; 还没写任何东西. ``path`` 已存在抛 ``FileExistsError``, 包内名字不合用抛 ``RarError``."""
    if os.path.lexists(path):
        raise FileExistsError(f"包已存在, 不覆盖: {path}")
    seen = {SUMS_NAME.casefold()}
    for name, source in members:
        if "\\" in name or not _usable(name, nested=tree is not None):
            raise RarError(f"{path.name}: {'包里只能平铺文件, ' if tree is None else ''}名字不合用: {name!r}")
        if tree is not None and isinstance(source, Path) and source != tree / name:
            raise RarError(f"{path.name}: {source} 不在包内路径 {name} 的位置")
        if (key := nfc(name).casefold()) in seen:
            raise RarError(f"{path.name}: 包里的文件名重复或占用了 {SUMS_NAME}: {name}")
        seen.add(key)
    return PackDraft(
        path=path,
        members=tuple(members),
        root=root,
        in_ledger=in_ledger,
        tree=tree,
        partial=path.with_name(f".{path.stem}.{uuid.uuid4().hex[:8]}.partial{path.suffix}"),
        snapshots={source: snapshot_of(source) for _, source in members if isinstance(source, Path)},
    )


def _digest(
    source: Path, cancel: threading.Event, copy_to: Path | None = None, on_chunk: Callable[[], None] | None = None
) -> RarSum:
    """读一遍 ``source`` 得出 SHA-1 与字节数, 要换名字的顺手写一份到 ``copy_to``."""
    digest = hashlib.sha1(usedforsecurity=False)
    size = 0
    with (
        stall.watched(source),  # (fork, Q425)
        source.open("rb") as handle,
        copy_to.open("wb") if copy_to is not None else nullcontext() as out,
    ):
        while chunk := handle.read(_CHUNK):
            stall.beat()
            if cancel.is_set():
                raise RarCancelled("计算 SHA-1 时已取消")
            digest.update(chunk)
            size += len(chunk)
            if out is not None:
                out.write(chunk)
            if on_chunk is not None:
                on_chunk()
    return RarSum(digest.hexdigest().upper(), size)


@dataclass(frozen=True, slots=True)
class RarSum:
    sha1: str
    size: int


def render_sums(sums: Iterable[tuple[str, RarSum]]) -> bytes:
    return "".join(f"{entry.sha1} {entry.size} {name}\n" for name, entry in sums).encode("utf-8")


def parse_sums(data: bytes) -> dict[str, RarSum]:
    """``SHA1SUMS`` 的内容 -> ``{包内文件名: 校验值}``; 有一行看不懂就抛 ``RarError``."""
    found: dict[str, RarSum] = {}
    try:
        for line in filter(None, data.decode("utf-8").split("\n")):  # 只认 LF, 不用会按别的字符断开的 splitlines
            sha1, size, name = line.split(" ", 2)
            if len(sha1) != 40 or not name or nfc(name) in found:
                raise ValueError(name)
            found[nfc(name)] = RarSum(sha1.upper(), int(size))
    except ValueError:
        raise RarError(f"包里的 {SUMS_NAME} 看不懂") from None
    return found


@contextmanager
def _written_files(draft: PackDraft) -> Generator[Path]:
    """现写的文件放在哪个文件夹; 出来时删掉."""
    if draft.tree is None:
        with tempfile.TemporaryDirectory(prefix="amane-pack-") as folder:
            yield Path(folder)
        return
    added = [
        draft.tree / name for name in (SUMS_NAME, *(n for n, source in draft.members if isinstance(source, bytes)))
    ]
    if taken := next((path.name for path in added if os.path.lexists(path)), None):
        raise RarError(f"{draft.path.name}: 源文件里已有 {taken}")
    try:
        yield draft.tree
    finally:
        for path in added:
            path.unlink(missing_ok=True)


def write_draft(draft: PackDraft, tool: RarTool, *, cancel: threading.Event, log: Callable[[str], None]) -> None:
    """打到临时名并核对: 每个源文件读一遍算 SHA-1 写进 ``SHA1SUMS``, 打包, ``rar t``, 包内名字与字节数逐个相等, 源文件没被改动.

    失败时临时文件已清掉.
    """
    try:
        _make_parent(draft)
        with _written_files(draft) as staging:
            packed: list[Path] = []
            sums: list[tuple[str, RarSum]] = []
            for name, source in draft.members:
                if isinstance(source, bytes):
                    packed.append(staging / name)
                    packed[-1].write_bytes(source)
                    sums.append(
                        (name, RarSum(hashlib.sha1(source, usedforsecurity=False).hexdigest().upper(), len(source)))
                    )
                elif draft.tree is not None or source.name == name:  # 大文件不复制, rar 直接读原文件
                    packed.append(source)
                    sums.append((name, _digest(source, cancel)))
                else:
                    packed.append(staging / name)
                    sums.append((name, _digest(source, cancel, copy_to=packed[-1])))
            packed.append(staging / SUMS_NAME)
            packed[-1].write_bytes(render_sums(sums))
            log(f"已算好 {len(sums)} 个文件的 SHA-1")
            timeout = rar_timeout(draft.total_size)
            tool.pack(draft.partial, packed, cancel=cancel, timeout=timeout, base=draft.tree)
            log(f"已打包: {draft.path.name}")
            expected = {nfc(name): entry.size for name, entry in sums}
            expected[SUMS_NAME] = packed[-1].stat().st_size
        tool.test(draft.partial, cancel=cancel, timeout=timeout)
        log("rar t 校验通过")
        verify_entries(expected, tool.list_entries(draft.partial, cancel=cancel, timeout=timeout))
        log("包内文件名与字节数与原文件一致")
        verify_unchanged(draft.snapshots)
    except BaseException:
        _remove_partial(draft)
        raise


def _make_parent(draft: PackDraft) -> None:
    """建包所在的目录, 逐级记下新建的以便撤掉."""
    missing: list[Path] = []
    current = draft.path.parent
    while not current.exists() and current not in (draft.root, current.parent):
        missing.append(current)
        current = current.parent
    for level in reversed(missing):
        level.mkdir()
        draft.created_dirs.append(level)
    parent = draft.path.parent
    if not parent.is_dir():
        raise FileNotFoundError(f"放包的目录不存在: {parent}")
    if draft.root is not None and not path_is_under(resolved_path(parent), resolved_path(draft.root)):
        raise RarError(f"压缩包位置的真实路径越出等待上传文件夹: {parent}")


def verify_entries(expected: dict[str, int], listed: Sequence[RarEntry]) -> None:
    """压缩包里恰好是这些文件: 文件名与字节数逐个相等, 不多不少."""
    actual: dict[str, int] = {}
    for entry in listed:
        if entry.name in actual:
            raise RarError(f"压缩包里的文件名重复: {entry.name}")
        actual[entry.name] = entry.size
    if actual.keys() != expected.keys():
        raise RarError(f"压缩包内容与原文件不符: 应有 {sorted(expected)}, 实有 {sorted(actual)}")
    for name, size in expected.items():
        if actual[name] != size:
            raise RarError(f"压缩包里 {name} 的字节数 {actual[name]} 与原文件 {size} 不符")


def verify_unchanged(snapshots: dict[Path, FileSnapshot]) -> None:
    """源文件的大小与修改时间仍是打包前的样子; 变了说明打包期间被改动, 压缩包不能代表它."""
    for member, before in snapshots.items():
        try:
            now = snapshot_of(member)
        except OSError as exc:
            raise RarError(f"打包期间无法读取原文件 {member}: {exc}") from exc
        if now != before:
            raise RarError(f"打包期间原文件被改动, 已放弃: {member}")


def place_drafts(drafts: Sequence[PackDraft]) -> None:
    """把全部临时包改成正式名 (绝不覆盖); 中途失败时这一批全部撤掉再抛出."""
    try:
        for draft in drafts:

            def place(draft: PackDraft = draft) -> None:
                fsops.raw_move(draft.partial, draft.path)

            if draft.in_ledger:
                fsops.create(draft.path, place, kind=outputs.OutputKind.OTHER)
            else:
                place()
            draft.placed = True
    except OSError:
        drop_drafts(drafts)
        raise


def drop_drafts(drafts: Sequence[PackDraft]) -> list[Path]:
    """撤掉这一批写出的包 (临时的与已改正式名的) 与新建的空目录; 返回没删掉的正式包. 不碰别人的文件."""
    stuck: list[Path] = []
    for draft in drafts:
        _remove_partial(draft)
        if not draft.placed:
            continue
        try:
            remove_pack(draft.path) if draft.in_ledger else draft.path.unlink(missing_ok=True)
            draft.placed = False
        except OSError as exc:
            logger.warning("pack removal failed", path=str(draft.path), error=str(exc))
            stuck.append(draft.path)
    for draft in reversed(drafts):  # 后建的先清, 共用的上级目录这样才删得掉
        for directory in reversed(draft.created_dirs):
            try:
                directory.rmdir()
            except OSError:
                break
        draft.created_dirs.clear()
    return stuck


def _remove_partial(draft: PackDraft) -> None:
    """名字带随机串, 只会是本次建的."""
    try:
        draft.partial.unlink(missing_ok=True)
    except OSError as exc:
        task_issues.warn("清掉没写完的包", draft.partial.name, exc)  # (fork)
        logger.warning("partial pack cleanup failed", path=str(draft.partial), error=str(exc))


def remove_pack(path: Path) -> None:
    """撤掉本次写的包 (后续步骤失败时回退); 经 ``fsops`` (记账时挪进存放处), 不存在算成功."""
    fsops.remove(path, missing_ok=True, kind=outputs.OutputKind.OTHER, own_new_file=True)


def sha1_of(path: Path, cancel: threading.Event, on_chunk: Callable[[], None] | None = None) -> str:
    """``on_chunk``: 每读完一块调一次 (fork)."""
    return _digest(path, cancel, on_chunk=on_chunk).sha1


def measure_pack(path: Path, cancel: threading.Event | None = None) -> PackFile:
    """(要把整个包读一遍) 写好并核对过的包的字节数与 SHA-1 (大写), 上传到 115 时用; 读不出来或中途取消时留空并记日志, 不算失败."""
    size: int | None = None
    try:
        size = path.stat().st_size
        return PackFile(size, sha1_of(path, cancel or threading.Event()))
    except RarCancelled:
        return PackFile(size, None)
    except OSError as exc:
        logger.warning("discard pack hash failed", path=str(path), error=str(exc))
        return PackFile(size, None)


def content_entries(tool: RarTool, archive: Path, *, cancel: threading.Event) -> list[RarEntry]:
    """包里的文件, 不含 ``SHA1SUMS``."""
    listed = tool.list_entries(archive, cancel=cancel, timeout=_BASE_TIMEOUT)
    return [entry for entry in listed if entry.name != SUMS_NAME]


def extract_pack(
    archive: Path, dest: Path, tool: RarTool, *, require_sums: bool, cancel: threading.Event | None = None
) -> None:
    """``rar t`` 通过后把 ``archive`` 解到空目录 ``dest``, 并按包里的 ``SHA1SUMS`` 核对 (见 ``extract_checked``)."""
    cancel = cancel or threading.Event()
    tool.test(archive, cancel=cancel, timeout=rar_timeout(archive.stat().st_size))
    extract_checked(archive, dest, tool, require_sums=require_sums, cancel=cancel)


def extract_checked(archive: Path, dest: Path, tool: RarTool, *, require_sums: bool, cancel: threading.Event) -> None:
    """解到空目录 ``dest`` 并核对: 解出来的恰好是 ``SHA1SUMS`` 列的文件 (带文件夹的按包内路径比), 大小与 SHA-1 都对得上, 然后删掉这份清单 (不会被放回
    媒体库). 对不上抛 ``RarError``, ``dest`` 由调用方清.

    ``require_sums``: 这个包该有清单 (登记里有 SHA-1 的, ``PackFile.has_sums``), 没有就报错; 为假时没有清单的旧包不核对.
    """
    tool.extract(archive, dest, cancel=cancel, timeout=rar_timeout(archive.stat().st_size))
    listing = dest / SUMS_NAME
    if not listing.is_file():
        if require_sums:
            raise RarError(f"包里没有 {SUMS_NAME}, 这个包应该带着它 (登记过 SHA-1 的包都有), 内容可能被换过")
        return
    expected = parse_sums(listing.read_bytes())
    children = [child for child in dest.rglob("*") if child != listing]
    if odd := sorted(str(child.relative_to(dest)) for child in children if not _plain(child)):
        raise RarError(f"解出了链接或空文件夹, 与 {SUMS_NAME} 不符: {odd}")
    extracted = [(child.relative_to(dest).as_posix(), child) for child in children if child.is_file()]
    found = {nfc(name): child for name, child in extracted}
    if len(extracted) != len(expected) or found.keys() != expected.keys():
        names = sorted(name for name, _ in extracted)
        raise RarError(f"解压内容与 {SUMS_NAME} 不符: 应有 {sorted(expected)}, 实有 {names}")
    for name, entry in expected.items():
        actual = _digest(found[name], cancel)
        if actual != entry:
            what = f"字节数 {actual.size} 不是 {entry.size}" if actual.size != entry.size else "SHA-1 对不上"
            raise RarError(f"解出的 {name} 与 {SUMS_NAME} 不符: {what}")
    listing.unlink()


def _plain(path: Path) -> bool:
    return not path.is_symlink() and (path.is_file() or (path.is_dir() and any(path.iterdir())))


def read_member(archive: Path, name: str, tool: RarTool) -> bytes:
    """只解出包里的 ``name`` 并返回内容 (核对这是哪部片的包时用, 不必解开整个包)."""
    with tempfile.TemporaryDirectory(prefix="amane-peek-") as temp:
        tool.extract(archive, Path(temp), cancel=threading.Event(), timeout=_BASE_TIMEOUT, members=(name,))
        return (Path(temp) / name).read_bytes()
