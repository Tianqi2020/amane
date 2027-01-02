"""清除整理后留在源目录里的旧文件: 判定 (只读) 与执行 (挪进回收目录).

整理把视频与字幕移走后, 源番号文件夹里还剩旧刮削器与媒体服务器留下的 NFO、图片、预告片、缩略图轨等.
本模块只认「明确属于这部片的旧资源」, 其余一律不动:

- 带视频名 / 番号前缀的 (``{名}.nfo``、``{名}-poster.jpg``、``{名}-trailer.mp4``、``{名}-320-10.bif`` ...) 只属于这部片;
- 无前缀的 (``poster.jpg``、``trailer.mp4``、``movie.nfo``、``extrafanart\\``、``.actors\\``) 只有目录里按番号归并后
  仅这一部片时才算, 否则跳过并报告 (判定复用 ``legacy_assets.is_sole``);
- 任何一部片当前成品的路径、视频、字幕、保留目录、工作文件、符号链接、修改时间晚于整理时刻的文件永远不动.

执行经 ``library/trash.py`` 挪进源库的 ``.amane_trash`` (可还原, 测试模式可撤回); 旧 NFO 挪走前先在数据目录留底.
判定与执行都是同步函数, 调用方放进线程; 数据库、设置与任务编排在 ``handlers/legacy_cleanup.py``.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

import structlog

from ..library import TrashBatch, ancestor_dirs, fsops, move_to_trash
from ..library.rules import PART_SUFFIX, RESERVED_DIRNAMES, TRASH_DIRNAME, is_work_file
from ..utils.hashing import file_sha256
from ..utils.path import is_name_surrogate, path_is_under, path_key, resolved_path
from .legacy_assets import (
    EXTRAFANART_DIRNAME,
    IMAGE_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    TRAILER_EXTENSIONS,
    UNREAD_TITLES,
    is_sole,
    subtitle_title_key,
    title_key,
    title_keys_of,
    video_extension_set,
)

logger = structlog.get_logger()

ACTORS_DIRNAME = ".actors"
"""Emby 在视频目录里建的演员头像目录."""

MTIME_SLACK_SECONDS = 2.0
"""比较修改时间的容差: FAT / exFAT 的时间只精确到 2 秒."""

LEGACY_NFO_DIRNAME = "nfo"
LEGACY_INDEX_NAME = "index.jsonl"
JUNK_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
"""只剩这些系统产物的目录算空."""

_IMAGE_NAMES = ("poster", "thumb", "fanart", "landscape", "banner", "logo", "clearart", "folder", "cover")
_IMAGE_SUFFIX = "(?:" + "|".join(_IMAGE_NAMES) + ")"
_IMAGE_EXT = "(?:" + "|".join(re.escape(ext.lstrip(".")) for ext in IMAGE_EXTENSIONS) + ")"
_PREFIXED_IMAGE_RE = re.compile(rf"-{_IMAGE_SUFFIX}\.{_IMAGE_EXT}")
_PREFIXED_TRAILER_RE = re.compile(r"-trailer(\.[a-z0-9]+)")
_PREFIXED_EMBY_RE = re.compile(r"-\d+-\d+\.bif|-mediainfo\.xml")
_BARE_IMAGE_RE = re.compile(rf"{_IMAGE_SUFFIX}\.{_IMAGE_EXT}")
_BARE_TRAILER_RE = re.compile(r"trailer(\.[a-z0-9]+)")
_BARE_NFO_NAMES = frozenset({"movie.nfo", "movie.nfo.bak"})
_NFO_SUFFIXES = (".nfo", ".nfo.bak")


class LegacyKind(StrEnum):
    NFO = "nfo"
    IMAGE = "image"
    TRAILER = "trailer"
    EMBY = "emby"
    """媒体服务器生成的缩略图轨 (``.bif``) 与媒体信息 (``-mediainfo.xml``)."""
    EXTRAFANART = "extrafanart"
    ACTORS = "actors"


class LegacySkipReason(StrEnum):
    """跳过的原因. 影片级原因让整部片不参与清除, 文件级原因只跳过那一项."""

    # 影片级
    MEDIA_MISSING = "media_missing"
    """库里已没有这个影片行, 或没有元数据."""
    NOT_CURRENT = "not_current"
    """影片之后又被挪动过 (库里的当前路径不是整理记录里的去向), 记录已过期."""
    VIDEO_MISSING = "video_missing"
    """去向的视频不在磁盘上, 成品核对不通过."""
    NFO_MISSING = "nfo_missing"
    """按去向库模板算出的新 NFO 不在磁盘上, 成品核对不通过."""
    SOURCE_VIDEO_PRESENT = "source_video_present"
    """源视频仍在源路径 (复制 / 链接方式, 或还没挪走): 旧文件还在为它服务."""
    SOURCE_DIR_MISSING = "source_dir_missing"
    OUTSIDE_LIBRARY = "outside_library"
    NEIGHBOUR_UNRESOLVED = "neighbour_unresolved"
    """同目录里有影片的成品路径算不出, 无法排除成品: 这部片整个不清除."""
    LINK_IN_PATH = "link_in_path"
    """源目录或其上级是目录链接 (junction / 符号链接): 路径可能指向库外, 不碰."""
    OTHER_VERSION_PRESENT = "other_version_present"
    """同一部片的其他版本或分段还在源目录里: 它们还在用这些旧文件."""
    OTHER_VERSION_UNKNOWN = "other_version_unknown"
    """(fork) 源目录、其中的视频或路径某一级读不出, 没法确认有没有别的版本: 这部片整个不清除."""
    LIBRARY_MISSING = "library_missing"
    # 文件级
    SUBTITLE_LEFT = "subtitle_left"
    """留下了本该随视频移走的字幕: 说明整理有问题, 不动它."""
    NEWER = "newer_than_organize"
    """修改时间晚于整理时刻, 可能是用户之后放的."""
    SHARED_DIR = "shared_directory"
    """无前缀文件所在目录里不止一部片, 不认领."""
    LIBRARY_ROOT = "library_root"
    """库根目录里的无前缀文件不认领."""
    LINK = "link"
    """符号链接 / 目录链接, 不跟随."""
    NOT_IMAGE = "not_image"
    """剧照 / 演员头像目录里不是图片的文件, 不认领."""
    NFO_RETAIN_FAILED = "nfo_retain_failed"
    """旧 NFO 没能在数据目录留底, 不挪."""
    CHANGED = "changed"
    """预览之后磁盘上的文件变了 (没了、换了、大小或修改时间不同)."""
    MOVE_FAILED = "move_failed"


FILM_LEVEL_REASONS = frozenset(
    {
        LegacySkipReason.MEDIA_MISSING,
        LegacySkipReason.NOT_CURRENT,
        LegacySkipReason.VIDEO_MISSING,
        LegacySkipReason.NFO_MISSING,
        LegacySkipReason.SOURCE_VIDEO_PRESENT,
        LegacySkipReason.SOURCE_DIR_MISSING,
        LegacySkipReason.OUTSIDE_LIBRARY,
        LegacySkipReason.LINK_IN_PATH,
        LegacySkipReason.NEIGHBOUR_UNRESOLVED,
        LegacySkipReason.OTHER_VERSION_PRESENT,
        LegacySkipReason.OTHER_VERSION_UNKNOWN,
        LegacySkipReason.LIBRARY_MISSING,
    }
)


@dataclass(frozen=True, slots=True)
class LegacyFile:
    """判定出的一个旧文件及其当时的状态 (执行前据此复验)."""

    path: Path
    kind: LegacyKind
    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class SkippedItem:
    reason: LegacySkipReason
    path: Path | None = None
    detail: str = ""


@dataclass(frozen=True)
class FilmInputs:
    """判定一部片的旧文件所需的全部事实 (由调用方从数据库与设置整理好)."""

    history_id: int
    media_file_id: int
    metadata_id: int | None
    number: str | None
    library_id: int
    library_root: Path
    source_video: Path
    dest_video: Path
    organized_at: datetime
    protected_files: frozenset[str] = frozenset()
    """所有仍有用的成品文件的 ``path_key`` (这个目录里每个影片按其库模板算出的 NFO / 图片 / 预告片)."""
    protected_dirs: frozenset[str] = frozenset()
    """成品剧照目录的 ``path_key``: 目录里的文件名随张数变, 整个目录不碰."""
    known_titles: frozenset[str] = frozenset()
    """源目录里出现过的片 (整理前的快照与整理记录里的名字): 保证先后清除的两部片不会误认领共用文件."""
    video_extensions: frozenset[str] = frozenset()
    subtitle_extensions: tuple[str, ...] = ()


@dataclass
class FilmPlan:
    """一部片的判定结果: 要挪走的文件、跳过的项, 或整部片不清除的原因."""

    inputs: FilmInputs
    files: list[LegacyFile] = field(default_factory=list)
    skips: list[SkippedItem] = field(default_factory=list)
    film_skip: LegacySkipReason | None = None
    film_skip_detail: str = ""
    incomplete: bool = False
    """执行前重新判定时有文件对不上预览而被丢掉: 即使其余都挪走了, 也不记为已清除."""

    @property
    def source_dir(self) -> Path:
        return self.inputs.source_video.parent

    @property
    def total_size(self) -> int:
        return sum(item.size for item in self.files)


def classify_name(name: str, prefixes: Collection[str]) -> tuple[LegacyKind, bool] | None:
    """文件名是不是旧资源: 返回 (类别, 是否带本片前缀); 不是返回 None. ``prefixes`` 是视频名与番号 (小写)."""
    lower = name.lower()
    for prefix in sorted(prefixes, key=len, reverse=True):
        if not prefix or not lower.startswith(prefix):
            continue
        rest = lower[len(prefix) :]
        if rest in _NFO_SUFFIXES:
            return LegacyKind.NFO, True
        if _PREFIXED_IMAGE_RE.fullmatch(rest):
            return LegacyKind.IMAGE, True
        trailer = _PREFIXED_TRAILER_RE.fullmatch(rest)
        if trailer is not None and trailer.group(1) in TRAILER_EXTENSIONS:
            return LegacyKind.TRAILER, True
        if _PREFIXED_EMBY_RE.fullmatch(rest):
            return LegacyKind.EMBY, True
    if lower in _BARE_NFO_NAMES:
        return LegacyKind.NFO, False
    if _BARE_IMAGE_RE.fullmatch(lower):
        return LegacyKind.IMAGE, False
    trailer = _BARE_TRAILER_RE.fullmatch(lower)
    if trailer is not None and trailer.group(1) in TRAILER_EXTENSIONS:
        return LegacyKind.TRAILER, False
    return None


def _is_link(path: Path, st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or is_name_surrogate(st)


def _scan(directory: Path) -> list[os.DirEntry[str]]:
    """目录的直接子项, 按名字排序; 读不了抛 ``OSError``."""
    with os.scandir(directory) as scanned:
        return sorted(scanned, key=lambda entry: entry.name)


def _walk_files(
    directory: Path, kind: LegacyKind, mtime_limit: float, out: list[LegacyFile], skips: list[SkippedItem]
) -> None:
    """目录 (剧照 / 演员头像) 里的文件, 不跟随符号链接与目录链接; 只认图片与系统产物, 其余跳过并报告."""
    try:
        entries = _scan(directory)
    except OSError as exc:
        skips.append(SkippedItem(LegacySkipReason.CHANGED, directory, f"目录无法读取: {exc}"))
        return
    for entry in entries:
        path = Path(entry.path)
        try:
            st = path.lstat()
        except OSError:
            continue
        if _is_link(path, st):
            skips.append(SkippedItem(LegacySkipReason.LINK, path))
        elif stat.S_ISDIR(st.st_mode):
            _walk_files(path, kind, mtime_limit, out, skips)
        elif stat.S_ISREG(st.st_mode):
            if path.suffix.lower() not in IMAGE_EXTENSIONS and entry.name.lower() not in JUNK_NAMES:
                skips.append(SkippedItem(LegacySkipReason.NOT_IMAGE, path))
            elif st.st_mtime > mtime_limit:
                skips.append(SkippedItem(LegacySkipReason.NEWER, path))
            else:
                out.append(LegacyFile(path, kind, st.st_size, st.st_mtime_ns))


_UNREACHABLE_WINERRORS = frozenset({15, 53, 67})
"""(fork) 盘符无效 / 网络路径找不到 / 网络名找不到: Python 报成 ``FileNotFoundError``, 其实是没连上."""


def _is_gone(exc: OSError) -> bool:
    """(fork) 确实不存在, 而不是一时访问不到."""
    return (
        isinstance(exc, FileNotFoundError | NotADirectoryError)
        and getattr(exc, "winerror", None) not in _UNREACHABLE_WINERRORS
    )


def _source_dir_problem(directory: Path, root: Path) -> str | None:
    """(fork) 源目录不能清时的说明: 空串 = 确实已经不在; 非空 = 读不出 (原始报错); None = 目录在.

    只有库根读得到、目录报的是「不存在」才算已经不在: 读不出的不能标成清干净.
    """
    try:
        if stat.S_ISDIR(directory.stat().st_mode):
            return None
    except OSError as exc:
        if not _is_gone(exc):
            return str(exc)
    try:
        root.stat()
    except OSError as exc:
        return f"库根读不到: {exc}"
    return ""


def _chain_problem(path: Path, root: Path, errors: list[str] | None = None) -> LegacySkipReason | None:
    """``path`` (库内的目录或文件) 的真实位置是否仍在库根里, 且从库根到它的每一级都不是链接.

    字面路径在库内、真实路径在库外只可能来自路径中的目录链接; 链接指回库内时字面路径与真实路径不同, 回收后
    还原不到原处, 同样不碰. (fork) 某一级读不出时返回 ``OTHER_VERSION_UNKNOWN``: 没查成不是「没有链接」, 原始报错记进 ``errors``.
    """
    if not path_is_under(path, root):
        return LegacySkipReason.OUTSIDE_LIBRARY
    if not path_is_under(resolved_path(path), resolved_path(root)):
        return LegacySkipReason.OUTSIDE_LIBRARY
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        try:
            st = current.lstat()
        except OSError as exc:
            logger.warning("legacy cleanup: path level unreadable", path=str(current), error=str(exc))
            if errors is not None:
                errors.append(str(exc))
            return LegacySkipReason.OTHER_VERSION_UNKNOWN
        if _is_link(current, st):
            return LegacySkipReason.LINK_IN_PATH
    return None


def _video_exts(inputs: FilmInputs) -> frozenset[str]:
    return video_extension_set(inputs.video_extensions)


def other_version_present(inputs: FilmInputs) -> Path | None:
    """源目录里还在的、属于同一部片的视频 (别的版本 / 分段): 视频名按番号归并后相同, 或文件名以本片视频名 / 番号开头.

    去向视频 (原地整理时就在这个目录) 与预告片不算.
    (fork) 目录列不出、同名视频读不出时抛 ``OSError``: 「读不到」不是「没有」. 目录或文件确实不在才算没有 (``_is_gone``).
    """
    stem = inputs.source_video.stem
    prefixes = {stem.lower()}
    own_keys = {title_key(stem)}
    if inputs.number:
        prefixes.add(inputs.number.lower())
        own_keys.add(title_key(inputs.number))
    exts = _video_exts(inputs)
    dest = path_key(inputs.dest_video)
    try:
        entries = _scan(inputs.source_video.parent)
    except OSError as exc:
        if _is_gone(exc):
            return None
        raise
    for entry in entries:
        path = Path(entry.path)
        if path.suffix.lower() not in exts or path_key(path) == dest:
            continue
        classified = classify_name(entry.name, prefixes)
        if classified is not None and classified[0] is LegacyKind.TRAILER:
            continue
        lower = entry.name.lower()
        if title_key(path.stem) not in own_keys and not any(prefix and lower.startswith(prefix) for prefix in prefixes):
            continue
        try:
            st = path.lstat()
        except OSError as exc:
            if _is_gone(exc):
                continue
            raise
        if not stat.S_ISDIR(st.st_mode):
            return path
    return None


def _film_skip(plan: FilmPlan) -> tuple[LegacySkipReason, str] | None:
    """整部片不清除的原因与说明; 能清时为 None."""
    inputs = plan.inputs
    directory = plan.source_dir
    root = inputs.library_root
    if not path_is_under(directory, root):
        return LegacySkipReason.OUTSIDE_LIBRARY, ""
    if (problem := _source_dir_problem(directory, root)) is not None:
        return LegacySkipReason.SOURCE_DIR_MISSING, problem
    errors: list[str] = []
    chain = _chain_problem(directory, root, errors)
    if chain is not None:
        return chain, f"{directory}: {errors[0]}" if errors else str(directory)
    try:
        other = other_version_present(inputs)
    except OSError as exc:
        return LegacySkipReason.OTHER_VERSION_UNKNOWN, str(exc)
    if other is not None:
        return LegacySkipReason.OTHER_VERSION_PRESENT, other.name
    return None


@dataclass(slots=True)
class _DirFacts:
    """判定源目录里每一项时要用的事实."""

    plan: FilmPlan
    prefixes: set[str]
    own_keys: set[str]
    sub_exts: set[str]
    mtime_limit: float
    at_root: bool
    in_dest_dir: bool
    dest_stem: str
    sole: bool = False
    not_sole: LegacySkipReason = LegacySkipReason.SHARED_DIR


def _dir_facts(plan: FilmPlan) -> _DirFacts:
    inputs = plan.inputs
    stem = inputs.source_video.stem
    prefixes = {stem.lower()}
    own_keys = {title_key(stem)}
    if inputs.number:
        prefixes.add(inputs.number.lower())
        own_keys.add(title_key(inputs.number))
    directory = plan.source_dir
    return _DirFacts(
        plan=plan,
        prefixes=prefixes,
        own_keys=own_keys,
        sub_exts={ext.lower() for ext in (*SUBTITLE_EXTENSIONS, *inputs.subtitle_extensions)},
        mtime_limit=inputs.organized_at.timestamp() + MTIME_SLACK_SECONDS,
        at_root=path_key(directory) == path_key(inputs.library_root),
        in_dest_dir=path_key(inputs.dest_video.parent) == path_key(directory),
        dest_stem=inputs.dest_video.stem.lower(),
    )


def _plan_dir(facts: _DirFacts, path: Path) -> None:
    """源目录下的子目录: 只认剧照与演员头像目录."""
    name = path.name.lower()
    kind = {EXTRAFANART_DIRNAME: LegacyKind.EXTRAFANART, ACTORS_DIRNAME: LegacyKind.ACTORS}.get(name)
    plan = facts.plan
    if kind is None or path_key(path) in plan.inputs.protected_dirs:
        return
    if facts.at_root:
        plan.skips.append(SkippedItem(LegacySkipReason.LIBRARY_ROOT, path))
    elif not facts.sole:
        plan.skips.append(SkippedItem(facts.not_sole, path))
    else:
        _walk_files(path, kind, facts.mtime_limit, plan.files, plan.skips)


def _plan_file(facts: _DirFacts, path: Path, st: os.stat_result) -> None:
    """源目录下的一个文件 (链接与目录之外的项)."""
    plan = facts.plan
    suffix = path.suffix.lower()
    if suffix in facts.sub_exts and facts.in_dest_dir and path.name.lower().startswith(f"{facts.dest_stem}."):
        return  # 原地整理: 去向视频的字幕是新放的成品, 不是残留
    if suffix in facts.sub_exts and subtitle_title_key(path.stem) in facts.own_keys:
        plan.skips.append(SkippedItem(LegacySkipReason.SUBTITLE_LEFT, path))
        return
    classified = classify_name(path.name, facts.prefixes)
    if classified is None:
        return
    kind, prefixed = classified
    if path_key(path) in plan.inputs.protected_files or not stat.S_ISREG(st.st_mode):
        return
    if not prefixed and facts.at_root:
        plan.skips.append(SkippedItem(LegacySkipReason.LIBRARY_ROOT, path))
    elif not prefixed and not facts.sole:
        plan.skips.append(SkippedItem(facts.not_sole, path))
    elif st.st_mtime > facts.mtime_limit:
        plan.skips.append(SkippedItem(LegacySkipReason.NEWER, path))
    else:
        plan.files.append(LegacyFile(path, kind, st.st_size, st.st_mtime_ns))


def _plan_entry(facts: _DirFacts, entry: os.DirEntry[str]) -> None:
    path = Path(entry.path)
    name = entry.name
    if name in RESERVED_DIRNAMES or name == TRASH_DIRNAME or is_work_file(path) or name.endswith(PART_SUFFIX):
        return
    try:
        st = path.lstat()
    except OSError:
        return
    if _is_link(path, st):
        # 先判链接再判目录: Linux 上指向目录的符号链接 lstat 得到的是链接类型, 不是目录.
        if name.lower() in (EXTRAFANART_DIRNAME, ACTORS_DIRNAME) or classify_name(name, facts.prefixes) is not None:
            facts.plan.skips.append(SkippedItem(LegacySkipReason.LINK, path))
    elif stat.S_ISDIR(st.st_mode):
        _plan_dir(facts, path)
    else:
        _plan_file(facts, path, st)


def plan_film(inputs: FilmInputs) -> FilmPlan:
    """只读: 源目录里这部片的旧文件. 影片级的前提 (成品核对等) 由调用方先判, 这里只看磁盘."""
    plan = FilmPlan(inputs)
    if (skip := _film_skip(plan)) is not None:
        plan.film_skip, plan.film_skip_detail = skip
        return plan
    facts = _dir_facts(plan)
    try:
        entries = _scan(plan.source_dir)
    except OSError as exc:
        plan.film_skip = LegacySkipReason.SOURCE_DIR_MISSING
        plan.film_skip_detail = str(exc)
        return plan
    # (fork) 「只有本片」用同一次读出的目录项算: 再读一次读不出会变成空目录.
    try:
        keys = title_keys_of(entries, inputs.video_extensions, tuple(facts.sub_exts))
    except OSError as exc:
        plan.film_skip = LegacySkipReason.OTHER_VERSION_UNKNOWN
        plan.film_skip_detail = str(exc)
        return plan
    facts.sole = is_sole(keys, inputs.source_video, inputs.known_titles)
    # (fork) 整理开始时没读出目录: 记成没查成, 不记成「目录里还有别的片」.
    if UNREAD_TITLES in inputs.known_titles:
        facts.not_sole = LegacySkipReason.OTHER_VERSION_UNKNOWN
    for entry in entries:
        _plan_entry(facts, entry)
    return plan


# --- 执行 ---


@dataclass
class FilmOutcome:
    moved: list[LegacyFile] = field(default_factory=list)
    skipped: list[SkippedItem] = field(default_factory=list)
    failed: list[SkippedItem] = field(default_factory=list)
    dirs_removed: int = 0
    batch: str | None = None
    """本部片的文件挪进的回收批次目录名."""

    @property
    def moved_size(self) -> int:
        return sum(item.size for item in self.moved)


def retain_nfo(
    path: Path,
    retain_dir: Path,
    *,
    library_id: int,
    metadata_id: int | None,
    number: str | None,
    batch: str,
) -> str:
    """把旧 NFO 原样复制到 ``{retain_dir}/nfo/<sha256>.nfo`` (同内容只存一份) 并追加索引行; 返回 sha256.

    任何一步失败抛 ``OSError`` (调用方据此不挪这个 NFO). 复制后回读校验, 校验不过删掉半成品再抛.
    """
    st = path.stat()
    digest = file_sha256(path)
    store = retain_dir / LEGACY_NFO_DIRNAME
    store.mkdir(parents=True, exist_ok=True)
    final = store / f"{digest}.nfo"
    if not (final.is_file() and final.stat().st_size == st.st_size):
        staging = store / f".{digest}.nfo{PART_SUFFIX}"
        try:
            with path.open("rb") as source, staging.open("wb") as target:
                while block := source.read(1 << 20):
                    target.write(block)
                target.flush()
                os.fsync(target.fileno())
            if file_sha256(staging) != digest:
                raise OSError(f"留底校验不一致: {path}")
            staging.replace(final)
        finally:
            if staging.exists():
                staging.unlink(missing_ok=True)
    record = {
        "path": str(path),
        "sha256": digest,
        "size": st.st_size,
        "mtime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(),
        "retained_at": datetime.now(UTC).isoformat(),
        "metadata_id": metadata_id,
        "number": number,
        "library_id": library_id,
        "batch": batch,
    }
    with (retain_dir / LEGACY_INDEX_NAME).open("a", encoding="utf-8") as index:
        index.write(json.dumps(record, ensure_ascii=False) + "\n")
        index.flush()
    return digest


def _unchanged(item: LegacyFile, library_root: Path) -> str | None:
    """复验: 文件还是预览时的那个普通文件. 不成立返回原因."""
    path = item.path
    if not path_is_under(path, library_root):
        return "不在库内"
    errors: list[str] = []
    chain = _chain_problem(path.parent, library_root, errors)
    if chain is LegacySkipReason.OTHER_VERSION_UNKNOWN:  # (fork)
        return f"上级目录读不出: {errors[0]}"
    if chain is not None:
        return "路径经过目录链接或已在库外"
    if any(part in RESERVED_DIRNAMES for part in path.relative_to(library_root).parts):
        return "位于保留目录"
    try:
        st = path.lstat()
    except FileNotFoundError:
        return "文件已不存在"
    except OSError as exc:
        return f"无法读取: {exc}"
    if _is_link(path, st) or not stat.S_ISREG(st.st_mode):
        return "已不是普通文件"
    if st.st_size != item.size or st.st_mtime_ns != item.mtime_ns:
        return "文件已被修改"
    return None


def _prune_dir(directory: Path, batch: TrashBatch, library_root: Path) -> bool:
    """目录为空 (或只剩系统产物, 产物先挪进回收目录) 时删除; 返回是否删了."""
    try:
        st_dir = directory.lstat()
    except OSError:
        return False
    if _is_link(directory, st_dir) or not stat.S_ISDIR(st_dir.st_mode) or _chain_problem(directory, library_root):
        return False
    try:
        entries = _scan(directory)
    except OSError:
        return False
    junk: list[Path] = []
    for entry in entries:
        path = Path(entry.path)
        try:
            st = path.lstat()
        except OSError:
            return False
        if entry.name.lower() in JUNK_NAMES and stat.S_ISREG(st.st_mode):
            junk.append(path)
        else:
            return False
    try:
        for path in junk:
            move_to_trash(path, batch, library_root)
        fsops.rmdir(directory, library_root=library_root)
    except OSError as exc:
        logger.warning("legacy cleanup: pruning directory failed", path=str(directory), error=str(exc))
        return False
    return True


def _blocked_now(inputs: FilmInputs) -> tuple[LegacySkipReason, str] | None:
    """执行前复验影片级前提: 不成立时整部片都不动."""
    if os.path.lexists(inputs.source_video):
        return LegacySkipReason.SOURCE_VIDEO_PRESENT, ""
    try:
        other = other_version_present(inputs)
    except OSError as exc:
        return LegacySkipReason.OTHER_VERSION_UNKNOWN, str(exc)
    if other is not None:
        return LegacySkipReason.OTHER_VERSION_PRESENT, other.name
    if not inputs.dest_video.is_file():
        return LegacySkipReason.VIDEO_MISSING, ""
    return None


def _move_one(
    item: LegacyFile, inputs: FilmInputs, batch: TrashBatch, retain_dir: Path | None, outcome: FilmOutcome
) -> None:
    """复验一个旧文件后挪进回收目录, 结果记进 ``outcome``; NFO 先留底."""
    root = inputs.library_root
    trash_dir = root / TRASH_DIRNAME
    problem = _unchanged(item, root)
    if problem is not None:
        outcome.skipped.append(SkippedItem(LegacySkipReason.CHANGED, item.path, problem))
        return
    try:
        if item.kind is LegacyKind.NFO:
            try:
                if retain_dir is None:
                    raise OSError("没有可用的留底目录")
                retain_nfo(
                    item.path,
                    retain_dir,
                    library_id=inputs.library_id,
                    metadata_id=inputs.metadata_id,
                    number=inputs.number,
                    batch=batch.directory(trash_dir).name,
                )
            except OSError as exc:
                outcome.skipped.append(SkippedItem(LegacySkipReason.NFO_RETAIN_FAILED, item.path, str(exc)))
                return
        dest = move_to_trash(item.path, batch, root)
    except OSError as exc:
        outcome.failed.append(SkippedItem(LegacySkipReason.MOVE_FAILED, item.path, str(exc)))
        return
    outcome.moved.append(item)
    outcome.batch = dest.relative_to(trash_dir).parts[0]


def _prune_emptied(moved: Iterable[LegacyFile], batch: TrashBatch, root: Path) -> int:
    """挪走文件后空下来的目录由深到浅删掉, 返回删了几个."""
    candidates: dict[str, Path] = {}
    for item in moved:
        for directory in ancestor_dirs(item.path, library_root=root):
            candidates[path_key(directory)] = directory
    ordered = sorted(candidates.values(), key=lambda d: len(d.parts), reverse=True)
    return sum(1 for directory in ordered if _prune_dir(directory, batch, root))


def execute_film(
    plan: FilmPlan,
    files: Iterable[LegacyFile],
    *,
    batch: TrashBatch,
    retain_dir: Path | None,
    remove_empty_dirs: bool,
) -> FilmOutcome:
    """把 ``files`` (必须是 ``plan.files`` 的子集) 挪进回收目录; 每一项先复验, 变了就跳过.

    影片级前提也复验一次: 源视频仍不在源路径、去向视频仍在. 不成立整部片都不动.
    """
    outcome = FilmOutcome()
    inputs = plan.inputs
    allowed = {path_key(item.path): item for item in plan.files}
    chosen = [allowed[key] for item in files if (key := path_key(item.path)) in allowed]
    if (blocked := _blocked_now(inputs)) is not None:
        reason, detail = blocked
        outcome.skipped = [SkippedItem(reason, item.path, detail) for item in chosen]
        return outcome
    for item in chosen:
        _move_one(item, inputs, batch, retain_dir, outcome)
    if remove_empty_dirs and outcome.moved:
        outcome.dirs_removed += _prune_emptied(outcome.moved, batch, inputs.library_root)
    return outcome
