"""弃置片的 ``movie.nfo`` 副本: 弃置后番号文件夹里没有正片, Emby 把预告片当成这个文件夹的影片, 去找
``<番号>-trailer.nfo`` 而读不到 ``<番号>.nfo``, 简介 / 标签 / 演员 / 评分全丢. 文件夹里再放一份内容相同的
``movie.nfo`` 后 Emby 就能读到完整元数据.

副本的第一行 (XML 声明之后) 带一条注释记下它由 Amane 写出、来自哪个 NFO; 只有带这条注释的 ``movie.nfo`` 才会被
改写或删除, 别人写的一律不动. 之后 ``<番号>.nfo`` 被 Amane 改写时 (``nfo_marks._write_atomic`` / ``nfo.write_nfo`` 的出口)
按注释里记的来源名同步副本. 写盘一律走 ``fsops`` (测试模式可撤回).
"""

from __future__ import annotations

import contextlib
import re
import uuid
from enum import StrEnum
from pathlib import Path
from urllib.parse import quote, unquote

import structlog
from pydantic import BaseModel, Field

from ..library import fsops
from ..library.journal import get_journal
from ..library.rules import is_skipped_media, is_video_media
from ..parsing.nfo_files import NFO_SUFFIX
from ..utils.threads import in_thread
from .nfo_backup import NfoLookup, find_nfo

logger = structlog.get_logger()

MOVIE_NFO_NAME = "movie.nfo"
_UTF8_BOM = b"\xef\xbb\xbf"
_MARK_RE = re.compile(r'<!-- amane-movie-nfo source="([^"]*)" -->')
_MARK_LINE_RE = re.compile(_MARK_RE.pattern + r"[ \t]*(?:\r?\n)?")
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>[ \t]*(?:\r?\n)?")
EMBY_NFO_WARNING = "检测到 Emby 自建 NFO {names}, 会挡住 movie.nfo, 请关掉 Emby 的 NFO 保存器并删除它"


class MirrorOutcome(StrEnum):
    WRITTEN = "written"
    """新写出或改写了副本."""
    UNCHANGED = "unchanged"
    """副本已是最新."""
    NO_NFO = "no_nfo"
    SKIPPED_MULTI = "skipped_multi"
    """文件夹里还有别的影片的视频, movie.nfo 只能属于一部片, 不写."""
    SKIPPED_FOREIGN = "skipped_foreign"
    """已有 movie.nfo 且不是 Amane 写的、内容也不同, 不覆盖."""
    SKIPPED_SOURCE = "skipped_source"
    """来源 NFO 本身是 Emby 自建的 (预告片的 NFO) 或不是 UTF-8, 不拿它当副本."""
    REMOVED = "removed"
    NOT_FOUND = "not_found"
    NOT_MIRROR = "not_mirror"
    """movie.nfo 不是 Amane 写的, 不删."""
    FAILED = "failed"


class MirrorResult(BaseModel):
    outcome: MirrorOutcome
    path: Path | None = None
    reason: str | None = None
    emby_nfos: list[str] = Field(default_factory=list, description="文件夹里 Emby 自建的 NFO (会挡住 movie.nfo)")

    @property
    def warnings(self) -> list[str]:
        return [EMBY_NFO_WARNING.format(names=", ".join(self.emby_nfos))] if self.emby_nfos else []


def _mark(source_name: str) -> str:
    # 注释里不能有连续两个减号; 来源名百分号编码并把 "-" 也转掉.
    return f'<!-- amane-movie-nfo source="{quote(source_name, safe="").replace("-", "%2D")}" -->'


def mirror_source_name(data: bytes) -> str | None:
    """``movie.nfo`` 的内容里记的来源 NFO 文件名; 不是 Amane 写的副本时为 None."""
    match = _MARK_RE.search(data[:2048].decode("utf-8", errors="ignore"))
    return unquote(match.group(1)) if match else None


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
    return nfo.name != MOVIE_NFO_NAME and is_skipped_media(nfo.with_suffix(".mp4"), trailer_pattern)


def emby_nfos_in(folder: Path, trailer_pattern: str | None) -> list[str]:
    try:
        return sorted(
            p.name
            for p in folder.iterdir()
            if p.is_file() and p.name.lower().endswith(NFO_SUFFIX) and is_emby_nfo(p, trailer_pattern)
        )
    except OSError:
        return []


def folder_has_other_movie(folder: Path, trailer_pattern: str | None) -> bool:
    """文件夹里是否还有影片的视频 (命中预告片规则的不算)."""
    try:
        return any(
            p.is_file() and is_video_media(p) and not is_skipped_media(p, trailer_pattern) for p in folder.iterdir()
        )
    except OSError:
        return True  # 看不清就当有, 宁可不写


def locate_source_nfo(video: Path, trailer_pattern: str | None) -> Path | None:
    """弃置片 (视频已不在) 的 NFO: 同名 ``<视频名>.nfo``, 否则文件夹里唯一的 NFO; 找不到或有歧义为 None."""
    same_name = video.with_suffix(NFO_SUFFIX)
    if same_name.is_file():
        return same_name
    found = find_nfo(video)
    if isinstance(found, NfoLookup) or found.name == MOVIE_NFO_NAME:
        return None
    return found


def _write_bytes(target: Path, data: bytes, library_root: Path | None) -> None:
    """测试模式: 经 ``fsops.create`` (已有的原件先挪进存放处, 撤回即恢复); 否则先写临时文件再改名顶替."""
    if get_journal().active:
        fsops.create(target, lambda: target.write_bytes(data), library_root=library_root)
        return
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(target)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _store(
    source: Path, source_data: bytes, trailer_pattern: str | None, library_root: Path | None, *, create: bool
) -> MirrorResult:
    target = source.with_name(MOVIE_NFO_NAME)
    emby = emby_nfos_in(source.parent, trailer_pattern)
    wanted = render_mirror(source_data, source.name)
    if wanted is None:
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_SOURCE, path=source, reason="NFO 不是 UTF-8 编码", emby_nfos=emby
        )
    existing = _read(target) if target.is_file() else None
    if existing is not None:
        if existing == wanted:
            return MirrorResult(outcome=MirrorOutcome.UNCHANGED, path=target, emby_nfos=emby)
        owner = mirror_source_name(existing)
        if owner is None and existing != source_data:
            return MirrorResult(
                outcome=MirrorOutcome.SKIPPED_FOREIGN,
                path=target,
                reason="已有不是 Amane 写的 movie.nfo, 内容与影片 NFO 不同, 不覆盖",
                emby_nfos=emby,
            )
    elif not create:
        return MirrorResult(outcome=MirrorOutcome.NOT_FOUND, path=target, emby_nfos=emby)
    try:
        _write_bytes(target, wanted, library_root)
    except OSError as exc:
        logger.warning("movie nfo write failed", path=str(target), error=str(exc))
        return MirrorResult(
            outcome=MirrorOutcome.FAILED, path=target, reason=f"写入 movie.nfo 失败: {exc}", emby_nfos=emby
        )
    logger.info("movie nfo written", path=str(target), source=source.name)
    return MirrorResult(outcome=MirrorOutcome.WRITTEN, path=target, emby_nfos=emby)


@in_thread
def ensure_movie_nfo(
    video: Path, *, trailer_pattern: str | None, library_root: Path | None = None, source: Path | None = None
) -> MirrorResult:
    """弃置后补写 ``movie.nfo``: 文件夹里只剩这一部片 (没有别的影片的视频) 时把它的 NFO 复制过去.

    ``video`` 是弃置片原来的视频路径 (已不在磁盘上), 据此定位 NFO 与文件夹; ``source`` 给了就直接用它.
    已有的 ``movie.nfo``: Amane 写的照常更新; 内容与 NFO 完全相同的收为副本; 其余 (别人写的) 不覆盖.
    """
    folder = video.parent
    if not folder.is_dir():
        return MirrorResult(outcome=MirrorOutcome.NO_NFO, reason="影片文件夹不存在")
    emby = emby_nfos_in(folder, trailer_pattern)
    nfo = source if source is not None else locate_source_nfo(video, trailer_pattern)
    if nfo is None:
        return MirrorResult(outcome=MirrorOutcome.NO_NFO, reason="找不到影片的 NFO", emby_nfos=emby)
    if is_emby_nfo(nfo, trailer_pattern):
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_SOURCE,
            path=nfo,
            reason="影片 NFO 是 Emby 为预告片自建的, 不复制",
            emby_nfos=emby,
        )
    if folder_has_other_movie(folder, trailer_pattern):
        return MirrorResult(
            outcome=MirrorOutcome.SKIPPED_MULTI, path=nfo, reason="文件夹里还有别的影片的视频", emby_nfos=emby
        )
    data = _read(nfo)
    if data is None:
        return MirrorResult(outcome=MirrorOutcome.FAILED, path=nfo, reason="读取 NFO 失败", emby_nfos=emby)
    return _store(nfo, data, trailer_pattern, library_root, create=True)


def sync_after_write(nfo: Path, *, library_root: Path | None = None) -> MirrorResult | None:
    """``nfo`` 刚被 Amane 写过: 文件夹里有记着它为来源的 ``movie.nfo`` 副本就同步; 其余情形什么也不做 (返回 None).

    任何失败只记日志, 不影响调用方的写入结果.
    """
    if nfo.name == MOVIE_NFO_NAME:
        return None
    target = nfo.with_name(MOVIE_NFO_NAME)
    try:
        if not target.is_file():
            return None
        existing = _read(target)
        if existing is None or mirror_source_name(existing) != nfo.name:
            return None
        data = _read(nfo)
        if data is None:
            return None
        result = _store(nfo, data, None, library_root, create=False)
    except Exception:
        logger.warning("movie nfo sync failed", path=str(nfo), exc_info=True)
        return None
    if result.outcome is MirrorOutcome.FAILED:
        logger.warning("movie nfo sync failed", path=str(target), reason=result.reason)
    return result


@in_thread
def remove_movie_nfo(folder: Path, *, library_root: Path | None = None) -> MirrorResult:
    """撤销弃置: 删掉文件夹里 Amane 写的 ``movie.nfo`` (测试模式挪进存放处, 可撤回); 别人写的不动."""
    target = folder / MOVIE_NFO_NAME
    if not target.is_file():
        return MirrorResult(outcome=MirrorOutcome.NOT_FOUND, path=target)
    data = _read(target)
    if data is None or mirror_source_name(data) is None:
        return MirrorResult(outcome=MirrorOutcome.NOT_MIRROR, path=target, reason="movie.nfo 不是 Amane 写的, 未删除")
    try:
        fsops.remove(target, library_root=library_root, missing_ok=True)
    except OSError as exc:
        logger.warning("movie nfo remove failed", path=str(target), error=str(exc))
        return MirrorResult(outcome=MirrorOutcome.FAILED, path=target, reason=f"删除 movie.nfo 失败: {exc}")
    logger.info("movie nfo removed", path=str(target))
    return MirrorResult(outcome=MirrorOutcome.REMOVED, path=target)
