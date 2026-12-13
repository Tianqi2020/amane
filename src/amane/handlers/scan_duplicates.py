"""只扫描的库在扫描后的同番号提醒: 只提醒, 不搁置、不改库、不动文件. 判定规则复用 ``organize/duplicates.py::are_duplicates``.

只扫描的库: 不自动整理 (``auto_organize`` 关) 且不是别的库的整理 / 纠错去向. 会整理的库由整理阶段的重复影片检查
(``handlers/duplicates.py``) 处理, 这里不重复提醒.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

import structlog

from ..db.models import Library, MediaFile
from ..library.rules import is_in_reserved_dir
from ..organize.duplicates import FileVersion, are_duplicates, file_version
from ..parsing import ContentType, parse_file_info
from ..utils.threads import existing_disk_path

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

SCAN_ONLY_DUPLICATES_ALERT = "scan_only_duplicates"
"""系统告警 code: 只扫描的库里有同番号的重复文件, ``params = {"library", "count", "detail"}``; 告警 key 按库区分."""
_DETAIL_GROUPS = 3
"""告警正文里最多列出的组数, 完整清单写日志."""


class _AlertSink(Protocol):
    def raise_alert(self, key: str, code: str, severity: Literal["warning", "error"], **params: str) -> bool: ...

    def clear(self, key: str) -> bool: ...


@dataclass(frozen=True)
class DuplicateMember:
    library_id: int
    library_name: str
    path: str
    version: FileVersion


@dataclass(frozen=True)
class DuplicateGroup:
    number: str
    members: tuple[DuplicateMember, ...]


def scan_only_library_ids(libraries: Sequence[Library]) -> set[int]:
    """不自动整理、且不是别的库整理 / 纠错去向的库."""
    targets = {t for lib in libraries for t in (lib.organize_target_id, lib.misfit_target_id) if t is not None}
    return {lib.id for lib in libraries if lib.id is not None and not lib.auto_organize and lib.id not in targets}


def _numbered(files: Sequence[MediaFile]) -> list[MediaFile]:
    """带上番号的文件: 还没刮削的 (``number`` 为空) 取文件名里解析出的, 解析不出的丢弃."""
    out: list[MediaFile] = []
    for media in files:
        number = media.number or parse_file_info(path=Path(media.path)).number
        if number:
            out.append(media if media.number else media.model_copy(update={"number": number}))
    return out


async def find_scan_only_duplicates(repo: Repository, library: Library) -> list[DuplicateGroup]:
    """``library`` 里的文件与 (任何库里) 同番号同版本的其它文件分成组, 每组至少含 ``library`` 里的一个文件; 按番号排序.

    文件须仍在磁盘上、不在保留目录; 预告片不算. 已绑定条目的两个文件须是同一条目 (兄弟条目不算), 没绑定的按番号相同算.
    """
    assert library.id is not None
    libraries = {lib.id: lib for lib in await repo.list_libraries() if lib.id is not None}
    mine = _numbered(await repo.list_media_files(library_id=library.id, limit=None))
    by_number: dict[str, list[MediaFile]] = {}
    for media in _numbered(await repo.list_media_files_by_numbers({m.number for m in mine if m.number})):
        if not is_in_reserved_dir(Path(media.path)):
            by_number.setdefault(str(media.number).upper(), []).append(media)
    trailer_patterns = {lid: lib.trailer_pattern for lid, lib in libraries.items()}
    metadata_ids = {m.metadata_id for m in mine if m.metadata_id is not None}
    content_types = {md.id: md.content_type for md in await repo.get_metadata_by_ids(sorted(metadata_ids))}
    members: dict[str, dict[int, MediaFile]] = {}
    for media in mine:
        assert media.number is not None and media.id is not None
        if is_in_reserved_dir(Path(media.path)) or await existing_disk_path(Path(media.path)) is None:
            continue
        content_type = content_types.get(media.metadata_id) or parse_file_info(path=Path(media.path)).content_type
        version = await asyncio.to_thread(file_version, media, content_type, trailer_patterns.get(media.library_id))
        for other in by_number.get(media.number.upper(), []):
            if other.id == media.id or await existing_disk_path(Path(other.path)) is None:
                continue
            if await asyncio.to_thread(
                are_duplicates, media, other, content_type, trailer_patterns, version, unbound_by_number=True
            ):
                group = members.setdefault(media.number.upper(), {})
                group[media.id] = media
                assert other.id is not None
                group[other.id] = other
    return [await _group(number, files, libraries, trailer_patterns) for number, files in sorted(members.items())]


async def _group(
    number: str, files: dict[int, MediaFile], libraries: dict[int, Library], trailer_patterns: dict[int, str]
) -> DuplicateGroup:
    out: list[DuplicateMember] = []
    for media in sorted(files.values(), key=lambda f: f.id or 0):
        content_type = parse_file_info(path=Path(media.path)).content_type
        version = await asyncio.to_thread(
            file_version,
            media,
            content_type if isinstance(content_type, ContentType) else None,
            trailer_patterns.get(media.library_id),
        )
        lib = libraries.get(media.library_id)
        out.append(DuplicateMember(media.library_id, lib.name if lib is not None else "", media.path, version))
    return DuplicateGroup(number, tuple(out))


def _describe(group: DuplicateGroup) -> str:
    items = " | ".join(
        f"[{m.library_name}] {m.path} ({m.version.version.value}/{m.version.source.value})" for m in group.members
    )
    return f"{group.number}: {items}"


async def notify_scan_only_duplicates(repo: Repository, library_id: int, alerts: _AlertSink | None) -> int:
    """扫描后的提醒: 只扫描的库有同番号的重复文件时登记告警 (按库一条, 内容相同不重复登记也不重复写日志), 没有了就清掉.

    只读; 返回重复的组数. 任何失败都只写日志, 不影响扫描结果.
    """
    key = f"{SCAN_ONLY_DUPLICATES_ALERT}:{library_id}"
    try:
        libraries = await repo.list_libraries()
        library = next((lib for lib in libraries if lib.id == library_id), None)
        groups = (
            await find_scan_only_duplicates(repo, library)
            if library is not None and library_id in scan_only_library_ids(libraries)
            else []
        )
    except Exception:
        logger.warning("scan-only duplicate check failed", library_id=library_id, exc_info=True)
        return 0
    if not groups:
        if alerts is not None:
            alerts.clear(key)
        return 0
    assert library is not None
    detail = "; ".join(_describe(g) for g in groups[:_DETAIL_GROUPS])
    if len(groups) > _DETAIL_GROUPS:
        detail += f"; ... (+{len(groups) - _DETAIL_GROUPS})"
    changed = (
        alerts.raise_alert(
            key,
            SCAN_ONLY_DUPLICATES_ALERT,
            "warning",
            library=library.name,
            count=str(len(groups)),
            detail=detail,
        )
        if alerts is not None
        else True
    )
    if changed:
        logger.warning(
            "scan-only library has duplicate numbers",
            library=library.name,
            groups=len(groups),
            items=[_describe(g) for g in groups],
        )
    return len(groups)
