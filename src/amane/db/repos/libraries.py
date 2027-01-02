import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple, Unpack

import structlog
from sqlalchemy import delete as sqla_delete
from sqlalchemy import or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...enums import DownloadableResource, LibraryAutomation, LibraryIngest, LibrarySeriesKind, LinkMode, MoveMode
from ...library import (
    DEFAULT_SUBTITLE_EXTENSIONS,
    DEFAULT_TRAILER_PATTERN,
    cloud_paths_overlap,
    fsops,
    normalize_subtitle_extensions,
    resolve_ingest_cloud_path,
    validate_blacklist_pattern,
    validate_min_file_size,
    validate_trailer_pattern,
)
from ...organize.path_templates import (
    VIDEO_TEMPLATE_DEFAULT,
    normalize_link_template,
    single_library_series_template_error,
    validate_extrafanart_name_template,
    validate_path_template,
)
from ...organize.strm_content import normalize_strm_content_template, validate_strm_content_template
from ...organize.target_library import (
    ORGANIZE_NAME_SUFFIX,
    misfit_name_suffix,
    opposite_kind,
    rewrite_video_template,
    unique_library_name,
)
from ...undo import recording  # (fork)
from ...utils.path import path_is_under, path_key, resolved_path
from ..models import Library, MediaFile, OrganizeIntent, Task, TaskStatus, TaskType, default_copy_resources
from ..removal_log import record_media
from ..repo_types import LibraryUpdates
from .base import RepositoryMixinBase, acquire_write_lock, chunks

logger = structlog.get_logger()


def _path_template_or_none(value: str | None) -> str | None:
    return None if value is None else validate_path_template(value)


def _extrafanart_name_or_none(value: str | None) -> str | None:
    """空白文件名模板按未设置处理, 交给默认值."""
    if value is None:
        return None
    stripped = value.strip()
    return None if not stripped else validate_extrafanart_name_template(stripped)


def _strm_content_or_none(value: str | None) -> str | None:
    normalized = normalize_strm_content_template(value)
    return None if normalized is None else validate_strm_content_template(normalized)


async def _reject_overlapping_cloud_path(
    session: AsyncSession,
    cloud_path: str,
    *,
    exclude_id: int | None = None,
) -> None:
    stmt = select(Library).where(Library.ingest == LibraryIngest.CLOUDDRIVE)
    if exclude_id is not None:
        stmt = stmt.where(col(Library.id) != exclude_id)
    others = (await session.exec(stmt)).all()
    for other in others:
        if other.cloud_path is not None and cloud_paths_overlap(cloud_path, other.cloud_path):
            raise ValueError("cloud_path 与已有 CloudDrive 媒体库重叠")


class LibraryBusy(Exception):
    """(fork) 删库被排队 / 运行中的任务挡住."""

    def __init__(self, blockers: LibraryDeleteBlockers) -> None:
        super().__init__(blockers)
        self.blockers = blockers


class LibraryDeleteBlockers(NamedTuple):
    test_undo: bool
    """有测试模式撤回任务."""
    organizing: list[str]
    """有整理任务的库名: 本库自己, 或以本库为整理 / 纠错去向的库."""


async def _delete_blockers(session: AsyncSession, library_id: int) -> LibraryDeleteBlockers:
    names = {
        row.id: row.name
        for row in await session.exec(
            select(Library).where(
                or_(
                    col(Library.id) == library_id,
                    col(Library.organize_target_id) == library_id,
                    col(Library.misfit_target_id) == library_id,
                )
            )
        )
    }
    tasks = await session.exec(
        select(Task).where(
            col(Task.status).in_((TaskStatus.QUEUED, TaskStatus.RUNNING)),
            col(Task.type).in_((TaskType.ORGANIZE, TaskType.TEST_MODE_UNDO)),
        )
    )
    test_undo = False
    organizing: set[str] = set()
    for task in tasks:
        if task.type is TaskType.TEST_MODE_UNDO:
            test_undo = True
        elif name := names.get(task.payload.get("library_id")):
            organizing.add(name)
    return LibraryDeleteBlockers(test_undo, sorted(organizing))


class LibraryDeleteReport(NamedTuple):
    media_count: int
    auto_organize_off: list[str]
    """整理去向是被删库、因此关掉了自动整理的库名."""
    series_check_off: list[str]
    """纠错去向是被删库、因此回到「不检查」的库名."""


def normalize_extra_paths(path: str, extra_paths: Sequence[str] | None) -> list[str]:
    """(fork) 额外文件夹: 解析为真实路径、去空白与重复、去掉与主文件夹相同的; 互相嵌套时报错.

    嵌套会让同一个文件同时落在两个文件夹下, 扫描与归属都说不清, 所以和主文件夹、彼此之间都不允许.
    """
    out: list[str] = []
    seen = {path_key(path)}
    for raw in extra_paths or []:
        stripped = raw.strip()
        if not stripped:
            continue
        resolved = str(resolved_path(stripped))
        key = path_key(resolved)
        if key in seen:
            continue
        for other in (path, *out):
            if path_is_under(resolved, other) or path_is_under(other, resolved):
                raise ValueError(f"额外文件夹 {resolved} 与本库的文件夹 {other} 互相嵌套")
        seen.add(key)
        out.append(resolved)
    return out


async def _validate_organize_targets(
    session: AsyncSession,
    *,
    library_id: int | None,
    path: str,
    move_mode: MoveMode,
    series_kind: LibrarySeriesKind,
    organize_target_id: int | None,
    misfit_target_id: int | None,
    extra_paths: Sequence[str] = (),
) -> None:
    """整理去向的组合约束; 不满足时抛带中文说明的 ``ValueError`` (API 转成 422)."""
    if series_kind is not LibrarySeriesKind.NONE and misfit_target_id is None:
        raise ValueError("库类型为单集库或系列库时, 必须设置「纠错到」的媒体库")
    if series_kind is LibrarySeriesKind.NONE and misfit_target_id is not None:
        raise ValueError("库类型为「不检查」时不能设置「纠错到」")
    targets = (("整理到", organize_target_id), ("纠错到", misfit_target_id))
    for label, target_id in targets:
        if target_id is None:
            continue
        if target_id == library_id:
            raise ValueError(f"「{label}」不能是本库自己")
        target = await session.get(Library, target_id)
        if target is None:
            raise ValueError(f"「{label}」指定的媒体库不存在: {target_id}")
        for root in (path, *extra_paths):
            if path_is_under(target.path, root) or path_is_under(root, target.path):
                raise ValueError(f"「{label}」的媒体库「{target.name}」与本库的目录互相嵌套")
    if any(target_id is not None for _, target_id in targets) and move_mode is not MoveMode.MOVE:
        raise ValueError("设置了整理去向的媒体库, 整理方式必须是「移动」")


_ORGANIZE_TARGET_FIELDS = frozenset(
    {
        "path",
        "extra_paths",
        "move_mode",
        "series_kind",
        "organize_target_id",
        "misfit_target_id",
        "organize_target_path",
        "misfit_target_path",
    }
)


# 单集库 ``{series}`` 校验的触发项: ``series_kind`` 与所有路径模板.
_SERIES_TEMPLATE_FIELDS = frozenset(
    {
        "series_kind",
        "video_template",
        "link_template",
        "strm_content_template",
        "thumb_template",
        "poster_template",
        "fanart_template",
        "extrafanart_template",
        "extrafanart_name_template",
        "nfo_template",
        "trailer_template",
        "subtitle_template",
    }
)


def _reject_id_and_path(label: str, target_id: int | None, target_path: str | None) -> None:
    if target_id is not None and target_path is not None:
        raise ValueError(f"「{label}」不能同时指定媒体库 id 与文件夹路径")


def _path_update(updates: LibraryUpdates, *, misfit: bool) -> str | None:
    """更新里的去向路径: 没给 (不改) 为 ``None``, 显式 null 与空串同为清空."""
    if misfit:
        return updates["misfit_target_path"] or "" if "misfit_target_path" in updates else None
    return updates["organize_target_path"] or "" if "organize_target_path" in updates else None


async def _find_library_by_root(session: AsyncSession, path: str) -> Library | None:
    """库根与 ``path`` (已解析为真实路径) 相同的库; 比较口径同 ``path_is_under``."""
    key = path_key(path)
    for lib in (await session.exec(select(Library))).all():
        if path_key(lib.path) == key:
            return lib
    return None


def _target_library_for(base: Library, *, name: str, path: str, layout: LibrarySeriesKind) -> Library:
    """按 ``base`` 的配置建去向库: 只整理、不监控、不再有自己的去向与链接树."""
    data = base.model_dump(exclude={"id"})
    data.update(
        name=name,
        path=path,
        automation=LibraryAutomation.NONE,
        auto_organize=False,
        ingest=LibraryIngest.NATIVE,
        cloud_path=None,
        extra_paths=[],
        series_kind=LibrarySeriesKind.NONE,
        organize_target_id=None,
        misfit_target_id=None,
        link_template=None,
        video_template=rewrite_video_template(base.video_template, layout),
    )
    return Library(**data)


async def _resolve_target_paths(
    session: AsyncSession,
    lib: Library,
    *,
    organize_target_path: str | None,
    misfit_target_path: str | None,
) -> list[Path]:
    """把填写的去向文件夹解析为库 id 写进 ``lib``: 正好是已有库的根就复用, 否则新建去向库 (已 flush).

    ``None`` 不处理, 空白串清空. 返回待创建的目录; 目录要等其余校验通过后再建, 失败时数据库随事务回滚.
    """
    if misfit_target_path is not None and misfit_target_path.strip() and lib.series_kind is LibrarySeriesKind.NONE:
        raise ValueError("库类型为「不检查」时不能设置「纠错到」")
    names = {row.name for row in (await session.exec(select(Library))).all()}
    to_make: list[Path] = []
    plans = (
        ("整理到", organize_target_path, ORGANIZE_NAME_SUFFIX, lib.series_kind),
        ("纠错到", misfit_target_path, misfit_name_suffix(lib.series_kind), opposite_kind(lib.series_kind)),
    )
    for label, raw, suffix, layout in plans:
        if raw is None:
            continue
        stripped = raw.strip()
        target_id: int | None = None
        if stripped:
            path = str(resolved_path(stripped))
            existing = await _find_library_by_root(session, path)
            if existing is not None:
                target_id = existing.id
            else:
                if any(path_is_under(path, root) or path_is_under(root, path) for root in lib.roots):
                    raise ValueError(f"「{label}」的文件夹与本库的目录互相嵌套")
                name = unique_library_name(lib.name + suffix, names)
                names.add(name)
                created = _target_library_for(lib, name=name, path=path, layout=layout)
                session.add(created)
                await session.flush()
                target_id = created.id
                to_make.append(Path(path))
        if label == "整理到":
            lib.organize_target_id = target_id
        else:
            lib.misfit_target_id = target_id
    return to_make


async def _make_target_dirs(paths: list[Path]) -> None:
    for path in paths:
        try:
            await asyncio.to_thread(fsops.mkdir, path)
        except OSError as exc:
            raise ValueError(f"无法创建去向文件夹 {path}: {exc}") from exc


class LibrariesRepoMixin(RepositoryMixinBase):
    async def library_at(self, base: Library, *, name: str, path: str, layout: LibrarySeriesKind) -> Library:
        """(fork) 根目录是 ``path`` 的媒体库; 没有就按 ``base`` 的配置建一个去向库并创建文件夹, 建不了抛 ``ValueError``."""
        async with self._write_session() as session:
            existing = await _find_library_by_root(session, path)
            if existing is not None:
                return existing
            taken = {row.name for row in (await session.exec(select(Library))).all()}
            created = _target_library_for(base, name=unique_library_name(name, taken), path=path, layout=layout)
            await _make_target_dirs([Path(path)])
            session.add(created)
            await session.commit()
            await session.refresh(created)
            return created

    async def create_library(
        self,
        name: str,
        path: str,
        automation: LibraryAutomation = LibraryAutomation.SCRAPE,
        auto_organize: bool = False,
        ingest: LibraryIngest = LibraryIngest.NATIVE,
        cloud_path: str | None = None,
        recursive: bool = True,
        patterns: list[str] | None = None,
        move_mode: MoveMode = MoveMode.MOVE,
        video_template: str = VIDEO_TEMPLATE_DEFAULT,
        link_template: str | None = None,
        link_mode: LinkMode = LinkMode.STRM,
        strm_content_template: str | None = None,
        thumb_template: str | None = None,
        poster_template: str | None = None,
        fanart_template: str | None = None,
        extrafanart_template: str | None = None,
        extrafanart_name_template: str | None = None,
        nfo_template: str | None = None,
        trailer_template: str | None = None,
        subtitle_template: str | None = None,
        subtitle_extensions: list[str] | None = None,
        write_nfo: bool = True,
        copy_resources: list[DownloadableResource] | None = None,
        trailer_pattern: str | None = None,
        blacklist_patterns: list[str] | None = None,
        min_file_size: int = 0,
        series_kind: LibrarySeriesKind = LibrarySeriesKind.NONE,
        organize_target_id: int | None = None,
        misfit_target_id: int | None = None,
        organize_target_path: str | None = None,
        misfit_target_path: str | None = None,
        extra_paths: list[str] | None = None,
    ) -> Library:
        _reject_id_and_path("整理到", organize_target_id, organize_target_path)
        _reject_id_and_path("纠错到", misfit_target_id, misfit_target_path)
        min_file_size = validate_min_file_size(min_file_size)
        cloud_path = resolve_ingest_cloud_path(ingest, cloud_path)
        video_template = validate_path_template(video_template)
        link_template = _path_template_or_none(normalize_link_template(link_template))
        strm_content_template = _strm_content_or_none(strm_content_template)
        thumb_template = _path_template_or_none(thumb_template)
        poster_template = _path_template_or_none(poster_template)
        fanart_template = _path_template_or_none(fanart_template)
        extrafanart_template = _path_template_or_none(extrafanart_template)
        extrafanart_name_template = _extrafanart_name_or_none(extrafanart_name_template)
        nfo_template = _path_template_or_none(nfo_template)
        trailer_template = _path_template_or_none(trailer_template)
        subtitle_template = _path_template_or_none(subtitle_template)
        path = str(resolved_path(path))
        extra_paths = normalize_extra_paths(path, extra_paths)
        async with self._write_session() as session:
            if cloud_path is not None:
                await _reject_overlapping_cloud_path(session, cloud_path)
            lib = Library(
                name=name,
                path=path,
                extra_paths=extra_paths,
                automation=automation,
                auto_organize=auto_organize,
                ingest=ingest,
                cloud_path=cloud_path,
                recursive=recursive,
                patterns=patterns if patterns is not None else [],
                move_mode=move_mode,
                video_template=video_template,
                link_template=normalize_link_template(link_template),
                link_mode=link_mode,
                strm_content_template=strm_content_template,
                thumb_template=thumb_template,
                poster_template=poster_template,
                fanart_template=fanart_template,
                extrafanart_template=extrafanart_template,
                extrafanart_name_template=extrafanart_name_template,
                nfo_template=nfo_template,
                trailer_template=trailer_template,
                subtitle_template=subtitle_template,
                subtitle_extensions=normalize_subtitle_extensions(
                    list(subtitle_extensions) if subtitle_extensions is not None else list(DEFAULT_SUBTITLE_EXTENSIONS)
                ),
                write_nfo=write_nfo,
                copy_resources=list(copy_resources) if copy_resources is not None else default_copy_resources(),
                trailer_pattern=validate_trailer_pattern(
                    trailer_pattern if trailer_pattern is not None else DEFAULT_TRAILER_PATTERN
                ),
                blacklist_patterns=[validate_blacklist_pattern(p) for p in (blacklist_patterns or [])],
                min_file_size=min_file_size,
                series_kind=series_kind,
                organize_target_id=organize_target_id,
                misfit_target_id=misfit_target_id,
            )
            to_make = await _resolve_target_paths(
                session,
                lib,
                organize_target_path=organize_target_path,
                misfit_target_path=misfit_target_path,
            )
            await _validate_organize_targets(
                session,
                library_id=None,
                path=path,
                move_mode=move_mode,
                series_kind=series_kind,
                organize_target_id=lib.organize_target_id,
                misfit_target_id=lib.misfit_target_id,
                extra_paths=extra_paths,
            )
            if (series_error := single_library_series_template_error(lib)) is not None:
                raise ValueError(series_error)
            await _make_target_dirs(to_make)
            session.add(lib)
            await session.commit()
            await session.refresh(lib)
            return lib

    async def list_libraries(self, watch_only: bool = False) -> list[Library]:
        async with self._session() as session:
            stmt = select(Library)
            if watch_only:
                stmt = stmt.where(Library.automation != LibraryAutomation.NONE)
            result = await session.exec(stmt)
            return list(result.all())

    async def get_library(self, library_id: int) -> Library | None:
        async with self._session() as session:
            return await session.get(Library, library_id)

    async def get_library_names(self, library_ids: Sequence[int]) -> dict[int, str]:
        """不存在的 id 不出现在结果中."""
        ids = list(dict.fromkeys(int(i) for i in library_ids if i))
        if not ids:
            return {}
        async with self._session() as session:
            rows = (await session.exec(select(Library.id, Library.name).where(col(Library.id).in_(ids)))).all()
            return {int(i): str(n) for i, n in rows if i is not None}

    async def get_library_for_path(self, file_path: str) -> Library | None:
        """最长前缀匹配. 仅迁移或无法解析归属时使用, 不是入库归属真值."""
        best: Library | None = None
        for lib in await self.list_libraries():
            if file_path.startswith(lib.path) and (best is None or len(lib.path) > len(best.path)):
                best = lib
        return best

    async def delete_library(self, library_id: int) -> int:
        """须同时删除归属 MediaFile, 否则留下悬空非空 FK. 返回被级联删除的文件数."""
        return (await self.delete_library_report(library_id)).media_count

    async def library_delete_blockers(self, library_id: int) -> LibraryDeleteBlockers:
        """(fork) 现在删这个库会被什么挡住."""
        async with self._session() as session:
            return await _delete_blockers(session, library_id)

    async def delete_library_report(self, library_id: int, *, refuse_busy: bool = False) -> LibraryDeleteReport:
        """同 ``delete_library``, 另给出因去向库被删而关掉自动整理 / 系列检查的库名.

        ``refuse_busy`` (fork): 删除事务里再查一次任务, 有挡路的抛 ``LibraryBusy``."""
        auto_organize_off: list[str] = []
        series_check_off: list[str] = []
        async with self._write_session() as session:
            await acquire_write_lock(session)
            lib = await session.get(Library, library_id)
            if lib is None:
                return LibraryDeleteReport(0, auto_organize_off, series_check_off)
            if refuse_busy:
                blockers = await _delete_blockers(session, library_id)
                if blockers.test_undo or blockers.organizing:
                    raise LibraryBusy(blockers)
            stmt = select(MediaFile).where(MediaFile.library_id == library_id)
            result = await session.exec(stmt)
            media_files = list(result.all())
            async with recording(  # (fork) 库设置、文件记录与指向本库的整理去向都能放回; 只动库, 不碰片库文件
                session,
                kind="library_delete",
                title=f"删除媒体库 {lib.name} ({len(media_files)} 个文件记录)",
                action="delete_library",
                entity="libraries",
                entity_id=library_id,
            ) as rec:
                await rec.capture("libraries", [library_id])
                await self._delete_library_rows(session, lib, media_files, auto_organize_off, series_check_off)
                await rec.commit()
            return LibraryDeleteReport(len(media_files), auto_organize_off, series_check_off)

    async def _delete_library_rows(
        self,
        session: AsyncSession,
        lib: Library,
        media_files: list[MediaFile],
        auto_organize_off: list[str],
        series_check_off: list[str],
    ) -> None:
        library_id = lib.id
        for mf in media_files:
            record_media(mf.id, mf.created_at)  # (fork)
            await session.delete(mf)
        # 整理意图表无外键: 删行时一并删掉, 免得 id 复用后被对账套到别的片上.
        deleted_ids = [mf.id for mf in media_files if mf.id is not None]
        for chunk in chunks(deleted_ids):
            await session.exec(sqla_delete(OrganizeIntent).where(col(OrganizeIntent.media_file_id).in_(chunk)))
        # 未声明 ORM relationship, UoW 不会排序删除顺序; 须先 flush 子表.
        await session.flush()
        # 无外键: 其它库指向本库的整理去向在此置空, 它们回到「整理在本库」.
        pointing = await session.exec(
            select(Library).where(
                or_(
                    col(Library.organize_target_id) == library_id,
                    col(Library.misfit_target_id) == library_id,
                )
            )
        )
        for other in pointing.all():
            if other.organize_target_id == library_id:
                other.organize_target_id = None
                # 去向没了就不能退化成在源库原地整理 (自动整理会按模板改动原库); 关掉自动整理, 手动整理仍可用.
                if other.auto_organize:
                    other.auto_organize = False
                    auto_organize_off.append(other.name)
                    logger.warning(
                        "organize target library deleted, auto organize turned off",
                        library_id=other.id,
                        deleted_library_id=library_id,
                    )
            if other.misfit_target_id == library_id:
                other.misfit_target_id = None
                # 单集 / 系列库必须有「纠错到」; 失去去向就回到「不检查」, 不再按系列判定去向.
                if other.series_kind is not LibrarySeriesKind.NONE:
                    other.series_kind = LibrarySeriesKind.NONE
                    series_check_off.append(other.name)
                    logger.warning(
                        "misfit target library deleted, series check turned off",
                        library_id=other.id,
                        deleted_library_id=library_id,
                    )
            session.add(other)
        await session.delete(lib)

    async def update_library(self, library_id: int, **updates: Unpack[LibraryUpdates]) -> Library | None:
        _reject_id_and_path("整理到", updates.get("organize_target_id"), updates.get("organize_target_path"))
        _reject_id_and_path("纠错到", updates.get("misfit_target_id"), updates.get("misfit_target_path"))
        path = updates.get("path")
        canonical_path = str(resolved_path(path)) if path is not None else None
        async with self._write_session() as session:
            lib = await session.get(Library, library_id)
            if lib is None:
                return None
            # 显式赋值, 禁止 setattr; 字段集由 LibraryUpdates 与 Library 静态对齐.
            if "name" in updates:
                lib.name = updates["name"]
            # 值未变时不改写形式: 老库的库路径可能还没解析为真实路径, 而索引行都是与它同一形式的写法,
            # 仅仅重新保存一次就把库根换成另一种写法, 会把同一个文件算成两条索引.
            if canonical_path is not None and path != lib.path:
                lib.path = canonical_path
            if "extra_paths" in updates or canonical_path is not None:
                lib.extra_paths = normalize_extra_paths(lib.path, updates.get("extra_paths", lib.extra_paths))
            if "automation" in updates:
                lib.automation = updates["automation"]
            if "auto_organize" in updates:
                lib.auto_organize = updates["auto_organize"]
            if "ingest" in updates:
                lib.ingest = updates["ingest"]
            if "cloud_path" in updates:
                lib.cloud_path = updates["cloud_path"]
            lib.cloud_path = resolve_ingest_cloud_path(lib.ingest, lib.cloud_path)
            if lib.cloud_path is not None:
                await _reject_overlapping_cloud_path(session, lib.cloud_path, exclude_id=library_id)
            if "recursive" in updates:
                lib.recursive = updates["recursive"]
            if "patterns" in updates:
                patterns = updates["patterns"]
                lib.patterns = patterns if patterns is not None else []
            if "move_mode" in updates:
                lib.move_mode = updates["move_mode"]
            if "video_template" in updates:
                lib.video_template = validate_path_template(updates["video_template"])
            if "link_template" in updates:
                lib.link_template = _path_template_or_none(normalize_link_template(updates["link_template"]))
            if "link_mode" in updates:
                lib.link_mode = updates["link_mode"]
            if "strm_content_template" in updates:
                lib.strm_content_template = _strm_content_or_none(updates["strm_content_template"])
            if "thumb_template" in updates:
                lib.thumb_template = _path_template_or_none(updates["thumb_template"])
            if "poster_template" in updates:
                lib.poster_template = _path_template_or_none(updates["poster_template"])
            if "fanart_template" in updates:
                lib.fanart_template = _path_template_or_none(updates["fanart_template"])
            if "extrafanart_template" in updates:
                lib.extrafanart_template = _path_template_or_none(updates["extrafanart_template"])
            if "extrafanart_name_template" in updates:
                lib.extrafanart_name_template = _extrafanart_name_or_none(updates["extrafanart_name_template"])
            if "nfo_template" in updates:
                lib.nfo_template = _path_template_or_none(updates["nfo_template"])
            if "trailer_template" in updates:
                lib.trailer_template = _path_template_or_none(updates["trailer_template"])
            if "subtitle_template" in updates:
                lib.subtitle_template = _path_template_or_none(updates["subtitle_template"])
            if "subtitle_extensions" in updates:
                extensions = updates["subtitle_extensions"]
                lib.subtitle_extensions = normalize_subtitle_extensions(
                    list(extensions) if extensions is not None else []
                )
            if "write_nfo" in updates:
                lib.write_nfo = updates["write_nfo"]
            if "copy_resources" in updates:
                resources = updates["copy_resources"]
                lib.copy_resources = resources if resources is not None else []
            if "trailer_pattern" in updates:
                lib.trailer_pattern = validate_trailer_pattern(updates["trailer_pattern"])
            if "blacklist_patterns" in updates:
                patterns = updates["blacklist_patterns"]
                lib.blacklist_patterns = [validate_blacklist_pattern(p) for p in (patterns or [])]
            if "min_file_size" in updates:
                lib.min_file_size = validate_min_file_size(updates["min_file_size"])
            if "series_kind" in updates:
                lib.series_kind = updates["series_kind"]
            if "organize_target_id" in updates:
                lib.organize_target_id = updates["organize_target_id"]
            if "misfit_target_id" in updates:
                lib.misfit_target_id = updates["misfit_target_id"]
            to_make: list[Path] = []
            if updates.keys() & {"organize_target_path", "misfit_target_path"}:
                to_make = await _resolve_target_paths(
                    session,
                    lib,
                    organize_target_path=_path_update(updates, misfit=False),
                    misfit_target_path=_path_update(updates, misfit=True),
                )
            # 只有动到这几项时才复核: 其它字段的修改不应被旧状态的组合问题卡住.
            if updates.keys() & _ORGANIZE_TARGET_FIELDS:
                await _validate_organize_targets(
                    session,
                    library_id=library_id,
                    path=lib.path,
                    move_mode=lib.move_mode,
                    series_kind=lib.series_kind,
                    organize_target_id=lib.organize_target_id,
                    misfit_target_id=lib.misfit_target_id,
                    extra_paths=lib.extra_paths,
                )
            # 同上: 升级前已违规的库, 改名、改黑名单等与模板无关的更新不被它卡住.
            if (
                updates.keys() & _SERIES_TEMPLATE_FIELDS
                and (series_error := single_library_series_template_error(lib)) is not None
            ):
                raise ValueError(series_error)
            await _make_target_dirs(to_make)
            session.add(lib)
            await session.commit()
            await session.refresh(lib)
            return lib
