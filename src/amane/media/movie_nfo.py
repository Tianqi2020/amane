"""弃置片的 ``movie.nfo`` 副本: 弃置后番号文件夹里没有正片, Emby 把预告片当成这个文件夹的影片, 去找
``<番号>-trailer.nfo`` 而读不到 ``<番号>.nfo``, 简介 / 标签 / 演员 / 评分全丢. 文件夹里再放一份内容相同的
``movie.nfo`` 后 Emby 就能读到完整元数据.

副本的第一行 (XML 声明之后) 带一条注释记下它由 Amane 写出、来自哪个 NFO. 改写只认这条注释: 注释里记的就是这次的
来源 (或记的那个来源已不在同一文件夹) 就按这次的来源重写, 不拿副本与来源比内容 (来源刚改写完, 两边本来就不同).
(fork) 现有副本不是成果清单里 Amane 写的那份 (被人改过, 或查不到记录) 时, 先挪进回收目录再写 (可还原; 写不成放回原处).
清单打不开或写不进时认不出来, 这次不改写.
删除还要求注释里记的来源仍在同一文件夹、副本内容与它现在的内容一致. 别人写的 (没有注释, 包括影片唯一的 NFO 就叫
``movie.nfo``) 一律不动, 也不收编. 之后 ``<番号>.nfo`` 被 Amane 改写时 (``nfo_marks._write_atomic`` /
``nfo.write_nfo`` 的出口) 按注释里记的来源名同步副本. 写盘一律走 ``fsops`` (测试模式可撤回), 删除挪进库里的回收目录.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from urllib.parse import quote

import structlog
from pydantic import BaseModel, Field

from .. import nfo_changes, task_issues  # (fork)
from ..concurrency import stall  # (fork, Q425)
from ..library import fsops, outputs
from ..library.journal import get_journal
from ..library.recycle import DEFAULT_BATCH_TTL_SECONDS
from ..library.rules import is_skipped_media
from ..library.trash import TrashBatch, drop_empty_batch, move_to_trash, undo_trash
from ..parsing.nfo_files import MIRROR_MARK_RE, NFO_SUFFIX, mirror_source_name
from ..sources.safeopen import DatabaseUnavailable
from ..utils.path import path_key
from ..utils.settle import write_in_thread
from .stale_tmp import remove_stale_nfo_tmps  # (fork)

logger = structlog.get_logger()

MOVIE_NFO_NAME = "movie.nfo"
_UTF8_BOM = b"\xef\xbb\xbf"
_MARK_LINE_RE = re.compile(MIRROR_MARK_RE.pattern + r"[ \t]*(?:\r?\n)?")
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>[ \t]*(?:\r?\n)?")
FOREIGN_REASON = (
    "已有不是 Amane 写的 movie.nfo, 不覆盖也不收编. Emby 会读这份 movie.nfo, 看不到 Amane 的元数据和「弃置」标签; "
    "确认不需要后删掉或改名它, 再点补写"
)
EMBY_NFO_WARNING = "检测到 Emby 自建 NFO {names}, 会挡住 movie.nfo, 请关掉 Emby 的 NFO 保存器并删除它"
MANIFEST_UNAVAILABLE_REASON = (
    "成果清单打不开或写不进, 认不出现有的 movie.nfo 是不是被人改过, 这次不改写, 下次同步再写"  # (fork)
)

# (fork) 写出去了但没记进清单的副本 (路径键 -> 内容哈希): 下次认得出是自己写的, 不再多留一份.
_unrecorded: dict[str, str] = {}
# (fork) 覆盖前留底的批次, 一小时内共用; 锁同时保证删空批次时没有别的线程正往里挪.
_keep_lock = threading.Lock()
_keep_batch: tuple[TrashBatch, float] | None = None


class MirrorOutcome(StrEnum):
    WRITTEN = "written"
    """新写出或改写了副本."""
    UNCHANGED = "unchanged"
    """副本已是最新."""
    NO_NFO = "no_nfo"
    SKIPPED_MULTI = "skipped_multi"
    """文件夹里还有别的片 (视频或旧刮削痕迹) 或就是库根, movie.nfo 只能属于一部片, 不写."""
    SKIPPED_FOREIGN = "skipped_foreign"
    """已有 movie.nfo 且不是 Amane 写的 (或来源另有其文件), 不覆盖、不收编. Emby 会读这份 movie.nfo, 读不到 Amane 的元数据与「弃置」标签."""
    SKIPPED_SOURCE = "skipped_source"
    """来源 NFO 本身就叫 movie.nfo (Emby 已能读到)、是 Emby 自建的 (预告片的 NFO) 或不是 UTF-8, 不拿它当副本."""
    SKIPPED_BUSY = "skipped_busy"
    """库里有整理 / 删除 / 弃置任务在跑, 这次跳过."""
    REMOVED = "removed"
    NOT_FOUND = "not_found"
    NOT_MIRROR = "not_mirror"
    """movie.nfo 不是 Amane 写的、来源对不上或内容已不一致, 不删."""
    FAILED = "failed"


class MirrorResult(BaseModel):
    outcome: MirrorOutcome
    path: Path | None = None
    reason: str | None = None
    emby_nfos: list[str] = Field(default_factory=list, description="文件夹里 Emby 自建的 NFO (会挡住 movie.nfo)")

    @property
    def warnings(self) -> list[str]:
        return [EMBY_NFO_WARNING.format(names=", ".join(self.emby_nfos))] if self.emby_nfos else []


def is_movie_nfo_name(name: str) -> bool:
    """``movie.nfo`` 不分大小写 (Windows / macOS 上 ``Movie.nfo`` 是同一个文件)."""
    return name.casefold() == MOVIE_NFO_NAME


def _mark(source_name: str) -> str:
    # 注释里不能有连续两个减号; 来源名百分号编码并把 "-" 也转掉.
    return f'<!-- amane-movie-nfo source="{quote(source_name, safe="").replace("-", "%2D")}" -->'


def render_mirror(source_data: bytes, source_name: str) -> bytes | None:
    """来源 NFO 的内容加上标记注释 (放在 XML 声明之后); 不是 UTF-8 时返回 None. 来源里已有的标记先去掉."""
    bom = source_data.startswith(_UTF8_BOM)
    try:
        text = (source_data[len(_UTF8_BOM) :] if bom else source_data).decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = _MARK_LINE_RE.sub("", text)
    newline = "\r\n" if "\r\n" in text else "\n"
    declaration = _XML_DECL_RE.match(text)
    head = declaration.group(0) if declaration else ""
    if head and not head.endswith("\n"):
        head += newline
    rendered = head + _mark(source_name) + newline + text[len(declaration.group(0)) if declaration else 0 :]
    return (_UTF8_BOM if bom else b"") + rendered.encode("utf-8")


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def is_emby_nfo(nfo: Path, trailer_pattern: str | None) -> bool:
    """预告片文件名对应的 NFO (``<番号>-trailer.nfo``): Emby 开着 NFO 保存器时给预告片自己建的."""
    return not is_movie_nfo_name(nfo.name) and is_skipped_media(nfo.with_suffix(".mp4"), trailer_pattern)


def _scan(folder: Path) -> list[Path] | None:
    """文件夹里的普通文件 (一次目录扫描, 后面的判断都用它; 是不是文件用列目录带回的信息, 不逐个 stat); 读不了为 None."""
    try:
        with os.scandir(folder) as entries:
            return [folder / entry.name for entry in entries if _entry_is_file(entry)]
    except OSError:
        return None


def _entry_is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file()
    except OSError:
        return False


def _is_nfo(path: Path) -> bool:
    return path.name.lower().endswith(NFO_SUFFIX)


def _has_other_movie(files: Iterable[Path], trailer_pattern: str | None, video_extensions: Iterable[str]) -> bool:
    """是否还有影片的视频 (扩展名取设置并上内置常见格式; 命中预告片规则的不算)."""
    from ..organize.legacy_assets import video_extension_set  # organize 包会反过来引用 media

    exts = video_extension_set(video_extensions)
    return any(p.suffix.lower() in exts and not is_skipped_media(p, trailer_pattern) for p in files)


def _marked_source(folder: Path, files: list[Path]) -> Path | None:
    """文件夹里已有的、带标记的 ``movie.nfo`` 记着的来源 NFO (它仍在同一文件夹时)."""
    keys = {path_key(p) for p in files}
    for path in files:
        if not is_movie_nfo_name(path.name):
            continue
        data = _read(path)
        name = mirror_source_name(data) if data is not None else None
        if name and not is_movie_nfo_name(name) and Path(name).name == name and path_key(folder / name) in keys:
            return folder / name
    return None


def _locate_source(video: Path, files: list[Path], trailer_pattern: str | None) -> Path | None:
    """弃置片 (视频已不在) 的 NFO: 已有副本记着的来源; 否则同名 ``<视频名>.nfo``; 否则文件夹里唯一不叫 ``movie.nfo`` 的
    NFO (Emby 自建的排在后面, 只剩它时也返回, 让调用方报告). 有歧义为 None."""
    marked = _marked_source(video.parent, files)
    if marked is not None:
        return marked
    same_name = video.with_suffix(NFO_SUFFIX)
    keys = {path_key(p): p for p in files}
    if path_key(same_name) in keys:
        return keys[path_key(same_name)]
    candidates = [p for p in files if _is_nfo(p) and not is_movie_nfo_name(p.name)]
    own = [p for p in candidates if not is_emby_nfo(p, trailer_pattern)]
    if len(own) == 1:
        return own[0]
    if not own and len(candidates) == 1:
        return candidates[0]
    return None


@stall.watching
def _write_bytes(target: Path, data: bytes, library_root: Path | None) -> None:
    """测试模式: 经 ``fsops.create`` (已有的原件先挪进存放处, 撤回即恢复); 否则先写临时文件再改名顶替."""
    if get_journal().active:
        fsops.create(target, lambda: target.write_bytes(data), library_root=library_root)
        return
    remove_stale_nfo_tmps([target.parent])  # (fork) 顺带清掉以前强杀留下的临时文件
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    existed = False
    try:
        tmp.write_bytes(data)
        existed = os.path.lexists(target)
        tmp.replace(target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    # 不经 fsops 的原地顶替: 成功之后补记成果清单.
    digest = hashlib.sha256(data).hexdigest()  # (fork)
    outputs.record_write(
        target, kind=outputs.OutputKind.NFO, library_root=library_root, existed=existed, content_sha256=digest
    )
    _note_recorded(target, digest)  # (fork)


def _note_recorded(target: Path, digest: str) -> None:
    """(fork) 刚写的副本有没有记进清单; 没记进就记在内存里."""
    if not outputs.tracking():
        return
    recorded = False
    with contextlib.suppress(DatabaseUnavailable, sqlite3.Error):
        recorded = outputs.is_recorded_file(target, digest)
    if recorded:
        _unrecorded.pop(outputs.output_key(target), None)
    else:
        _unrecorded[outputs.output_key(target)] = digest


def _written_by_us(target: Path, data: bytes) -> bool | None:
    """(fork) 磁盘上这份是不是 Amane 上次写的那份; 清单打不开或写不进返回 ``None``."""
    if not outputs.writable():
        return None
    digest = hashlib.sha256(data).hexdigest()
    try:
        if _unrecorded.get(outputs.output_key(target)) == digest or outputs.is_recorded_file(target, digest):
            return True
        return outputs.noted_unrecorded(target, digest)  # (fork, Q554) 重启后内存备忘没了
    except DatabaseUnavailable, sqlite3.Error:
        return None


def _move_aside(target: Path, library_root: Path | None) -> Path:
    """(fork) 覆盖前把现有副本挪进回收目录."""
    global _keep_batch
    with _keep_lock:
        now = time.monotonic()
        if _keep_batch is None or now - _keep_batch[1] >= DEFAULT_BATCH_TTL_SECONDS:
            _keep_batch = (TrashBatch.start(), now)
        return move_to_trash(target, _keep_batch[0], library_root)


def _put_back(kept: Path, target: Path, library_root: Path | None) -> None:
    """(fork) 没写成: 原样放回, 放回后空掉的批次删掉."""
    with _keep_lock:
        if undo_trash(kept, target, library_root=library_root) is None:
            drop_empty_batch(kept, target, library_root)


def _store(
    source: Path, source_data: bytes, files: list[Path], library_root: Path | None, emby: list[str], *, create: bool
) -> MirrorResult:
    target = source.with_name(MOVIE_NFO_NAME)
    if is_movie_nfo_name(source.name) or path_key(source) == path_key(target):
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_SOURCE, path=source, reason="影片 NFO 本身就是 movie.nfo", emby_nfos=emby
        )
    wanted = render_mirror(source_data, source.name)
    if wanted is None:
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_SOURCE, path=source, reason="NFO 不是 UTF-8 编码", emby_nfos=emby
        )
    existing_path = next((p for p in files if is_movie_nfo_name(p.name)), None)
    keep_old = False  # (fork)
    if existing_path is not None:
        target = existing_path
        existing = _read(target)
        if existing is None:
            return MirrorResult(
                outcome=MirrorOutcome.FAILED, path=target, reason="读取已有的 movie.nfo 失败", emby_nfos=emby
            )
        if existing == wanted:
            return MirrorResult(outcome=MirrorOutcome.UNCHANGED, path=target, emby_nfos=emby)
        owner = mirror_source_name(existing)
        if owner is None:
            return MirrorResult(
                outcome=MirrorOutcome.SKIPPED_FOREIGN,
                path=target,
                reason=FOREIGN_REASON,
                emby_nfos=emby,
            )
        if owner.casefold() != source.name.casefold() and any(
            path_key(p) == path_key(source.with_name(owner)) for p in files
        ):
            return MirrorResult(
                outcome=MirrorOutcome.SKIPPED_FOREIGN,
                path=target,
                reason=f"movie.nfo 是 {owner} 的副本, 不改写成别的 NFO",
                emby_nfos=emby,
            )
        # (fork) 测试模式下 ``fsops.create`` 本来就把旧件存起来了.
        if not get_journal().active:
            ours = _written_by_us(target, existing)
            if ours is None:
                return MirrorResult(
                    outcome=MirrorOutcome.FAILED, path=target, reason=MANIFEST_UNAVAILABLE_REASON, emby_nfos=emby
                )
            keep_old = not ours
    elif not create:
        return MirrorResult(outcome=MirrorOutcome.NOT_FOUND, path=target, emby_nfos=emby)
    kept: Path | None = None
    try:
        if keep_old:  # (fork) 挪不走就不覆盖
            kept = _move_aside(target, library_root)
        _write_bytes(target, wanted, library_root)
    except OSError as exc:
        if kept is not None:
            _put_back(kept, target, library_root)
        logger.warning("movie nfo write failed", path=str(target), error=str(exc))
        return MirrorResult(
            outcome=MirrorOutcome.FAILED, path=target, reason=f"写入 movie.nfo 失败: {exc}", emby_nfos=emby
        )
    logger.info("movie nfo written", path=str(target), source=source.name)
    return MirrorResult(outcome=MirrorOutcome.WRITTEN, path=target, emby_nfos=emby)


@write_in_thread
def ensure_movie_nfo(
    video: Path,
    *,
    trailer_pattern: str | None,
    library_root: Path | None = None,
    source: Path | None = None,
    video_extensions: Iterable[str] = (),
    number: str | None = None,
) -> MirrorResult:
    """弃置后补写 ``movie.nfo``: 文件夹里只剩这一部片时把它的 NFO 复制过去.

    「只剩这一部片」= 没有别的影片的视频 (扩展名取 ``video_extensions`` 并上内置格式, 预告片不算), 且文件夹里
    出现过的片 (``legacy_assets.title_keys``: 视频与旧刮削痕迹按番号归并) 都是这部片的视频名或番号; 文件夹就是
    库根 (平铺) 一律不写. ``video`` 是弃置片原来的视频路径 (已不在磁盘上); ``source`` 给了就直接用它作为 NFO.
    已有的 ``movie.nfo``: Amane 写的照常更新; 别人写的不覆盖也不收编.
    """
    from ..organize.legacy_assets import title_key, title_keys_of  # organize 包会反过来引用 media

    folder = video.parent
    try:  # (fork) 只读一次目录: 文件清单和别的片的痕迹用同一份, 某一项读不出按整个读不了
        with os.scandir(folder) as scanned:
            entries = list(scanned)
        files = [folder / entry.name for entry in entries if entry.is_file()]
    except OSError:
        return MirrorResult(outcome=MirrorOutcome.NO_NFO, reason="影片文件夹不存在或读不了")
    emby = sorted(p.name for p in files if _is_nfo(p) and is_emby_nfo(p, trailer_pattern))
    nfo = source if source is not None else _locate_source(video, files, trailer_pattern)
    if nfo is None:
        sole = next((p for p in files if is_movie_nfo_name(p.name)), None)
        if sole is not None and not any(_is_nfo(p) and not is_movie_nfo_name(p.name) for p in files):
            existing = _read(sole)
            if existing is not None and mirror_source_name(existing) is None:
                return MirrorResult(
                    outcome=MirrorOutcome.SKIPPED_SOURCE,
                    path=sole,
                    reason="影片 NFO 本身就是 movie.nfo, Emby 已能读到",
                    emby_nfos=emby,
                )
        return MirrorResult(outcome=MirrorOutcome.NO_NFO, reason="找不到影片的 NFO", emby_nfos=emby)
    if is_movie_nfo_name(nfo.name):
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_SOURCE, path=nfo, reason="影片 NFO 本身就是 movie.nfo", emby_nfos=emby
        )
    if is_emby_nfo(nfo, trailer_pattern):
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_SOURCE,
            path=nfo,
            reason="影片 NFO 是 Emby 为预告片自建的, 不复制",
            emby_nfos=emby,
        )
    if library_root is not None and path_key(folder) == path_key(library_root):
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_MULTI,
            path=nfo,
            reason="影片文件夹就是库根 (平铺), movie.nfo 会被所有片共用, 不写",
            emby_nfos=emby,
        )
    if _has_other_movie(files, trailer_pattern, video_extensions):
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_MULTI, path=nfo, reason="文件夹里还有别的影片的视频", emby_nfos=emby
        )
    own = {title_key(video.stem)} | ({title_key(number)} if number else set())
    others = sorted(title_keys_of(entries, video_extensions) - own)
    if others:
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_MULTI,
            path=nfo,
            reason=f"文件夹里还有别的片的痕迹: {', '.join(others[:3])}",
            emby_nfos=emby,
        )
    data = _read(nfo)
    if data is None:
        return MirrorResult(outcome=MirrorOutcome.FAILED, path=nfo, reason="读取 NFO 失败", emby_nfos=emby)
    return _store(nfo, data, files, library_root, emby, create=True)


def sync_after_write(nfo: Path, *, library_root: Path | None = None) -> MirrorResult | None:
    """``nfo`` 刚被 Amane 写过: 文件夹里有记着它为来源的 ``movie.nfo`` 副本就同步; 其余情形什么也不做 (返回 None).

    任何失败只记日志, 不影响调用方的写入结果.
    """
    nfo_changes.note(nfo)  # (fork, Q135) 任务结束时让 Emby 刷新
    if is_movie_nfo_name(nfo.name):
        return None
    try:
        # 绝大多数文件夹没有副本: 先只列文件名 (不 stat、不读内容), 没有 movie.nfo 就直接返回.
        if not any(is_movie_nfo_name(name) for name in os.listdir(nfo.parent)):  # noqa: PTH208 -- 只要文件名, 不要 Path 对象
            return None
        files = _scan(nfo.parent)
        if files is None:
            return None
        target = next((p for p in files if is_movie_nfo_name(p.name)), None)
        if target is None:
            return None
        existing = _read(target)
        owner = mirror_source_name(existing) if existing is not None else None
        if owner is None or owner.casefold() != nfo.name.casefold():
            return None
        data = _read(nfo)
        if data is None:
            return None
        result = _store(nfo, data, files, library_root, [], create=False)
    except Exception as exc:
        task_issues.warn("同步 movie.nfo 副本", nfo.name, exc)
        logger.warning("movie nfo sync failed", path=str(nfo), exc_info=True)
        return None
    if result.outcome is MirrorOutcome.FAILED:
        task_issues.warn("同步 movie.nfo 副本", nfo.name, result.reason or "")  # (fork) 进任务提示
        logger.warning("movie nfo sync failed", path=str(nfo.with_name(MOVIE_NFO_NAME)), reason=result.reason)
    return result


def _not_mirror(target: Path, reason: str) -> MirrorResult:
    return MirrorResult(outcome=MirrorOutcome.NOT_MIRROR, path=target, reason=f"movie.nfo 没有删除: {reason}")


@write_in_thread
def remove_movie_nfo(folder: Path, *, library_root: Path | None, batch: TrashBatch) -> MirrorResult:
    """撤销弃置: 把文件夹里 Amane 写的 ``movie.nfo`` 挪进库里的回收目录 (可在界面还原; 测试模式同时记账).

    只删确定是副本的: 内容带标记, 标记里的来源名不是 ``movie.nfo``, 来源文件还在同一文件夹, 且副本内容正好等于
    来源现在的内容渲染出的副本. 任一条不满足就不删并写明原因.
    """
    files = _scan(folder)
    target = next((p for p in files or [] if is_movie_nfo_name(p.name)), None)
    if target is None:
        return MirrorResult(outcome=MirrorOutcome.NOT_FOUND, path=folder / MOVIE_NFO_NAME)
    data = _read(target)
    if data is None:
        return _not_mirror(target, "读取失败")
    owner = mirror_source_name(data)
    if owner is None:
        return _not_mirror(target, "不是 Amane 写的")
    if is_movie_nfo_name(owner) or Path(owner).name != owner:
        return _not_mirror(target, "标记里的来源不合法")
    source = folder / owner
    source_data = _read(source) if source.is_file() else None
    if source_data is None:
        return _not_mirror(target, f"来源 {owner} 不在同一文件夹")
    if render_mirror(source_data, owner) != data:
        return _not_mirror(target, f"内容与来源 {owner} 现在的内容不一致")
    try:
        move_to_trash(target, batch, library_root)
    except OSError as exc:
        logger.warning("movie nfo remove failed", path=str(target), error=str(exc))
        return MirrorResult(outcome=MirrorOutcome.FAILED, path=target, reason=f"删除 movie.nfo 失败: {exc}")
    logger.info("movie nfo removed", path=str(target))
    return MirrorResult(outcome=MirrorOutcome.REMOVED, path=target)
