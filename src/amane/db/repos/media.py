import json
import os
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePath
from typing import Any, NamedTuple, Unpack

from sqlalchemy import and_, func, or_, text
from sqlalchemy import column as sql_column
from sqlalchemy import delete as sqla_delete
from sqlalchemy.sql.functions import count
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ...parsing import (
    ContentType,
    FilePhase,
    FilePhaseSummary,
    Mosaic,
    StereoFormat,
    VideoSize,
    effective_definition,
    file_phase_from_path,
    summarize_file_phases,
)
from ...parsing.file_info import SUBTITLE_MATCH_VERSION
from ...undo import BATCH_SIZE, new_batch, staged  # (fork)
from ...utils.collections import unique_ids
from ...utils.path import nfc_path, path_is_under, path_key
from ..models import (
    DuplicateReview,
    DuplicateReviewStatus,
    Library,
    MediaFile,
    MediaFileStatus,
    MediaSortField,
    Metadata,
    OrganizeIntent,
    SortOrder,
)
from ..removal_log import record_media
from ..repo_types import (
    _MEDIA_SORT_COLUMNS,
    DuplicateOutcome,
    MediaFileUpdates,
    RemovedMediaFiles,
    _apply_media_phase_filters,
    _order_clause,
    _utcnow,
)
from ..search_pattern import LIKE_ESCAPE, contains_pattern  # (fork)
from .base import SQL_IN_CHUNK_SIZE, RepositoryMixinBase, acquire_write_lock, chunks


def _in_ids(column: Any, ids: Sequence[int]) -> Any:
    """(fork) 分页 / 排序的查询没法分批: id 太多时整批作一个 JSON 参数绑进去."""
    if len(ids) <= SQL_IN_CHUNK_SIZE:
        return column.in_(ids)
    name = f"ids_{column.key}"
    values = text(f"SELECT value FROM json_each(:{name})").bindparams(**{name: json.dumps(list(ids))})
    return column.in_(values.columns(sql_column("value")))


def _apply_path_phase(media: MediaFile, *, keep_file_marks: bool = False) -> None:
    """path 是真值, 相位列与 path_key 是投影; 创建与改 path 时必须回填.

    只回填 path 能推出的列 (有效分辨率另由 ``sync_definition`` 回填). 同目录字幕不是 path 的投影,
    由调用方另经 ``handlers._common.refresh_external_subtitle`` 写入.

    ``keep_file_marks``: 新 path 里没有版本标记时保留原值. 整理 / 还原改名按模板
    (``{number}[-CD{cd?}].{ext}``), 文件名不再带 流出 / 破解 / 无码 / -UC,
    但版本 (查重依据) 是文件的属性, 改名不得清掉. 新 path 带标记时以路径为准.
    """
    phase = file_phase_from_path(media.path)
    if phase["mosaic"] is not None or not keep_file_marks:
        media.mosaic = phase["mosaic"]
    media.path_key = path_key(media.path)


def _media_files_under_statement(library_id: int, root: str) -> SelectOfScalar[MediaFile]:
    """构造 path 为 root 自身或其后代的候选查询; root 须为绝对路径, 与 Library.path 同源."""
    root_key = path_key(root)
    prefix = root_key if root_key.endswith(os.sep) else root_key + os.sep
    # 前缀末字是分隔符 (ASCII), 加一即得到开区间上界; 用范围让 path_key 索引可用.
    upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    return select(MediaFile).where(
        col(MediaFile.library_id) == library_id,
        or_(
            col(MediaFile.path_key) == root_key,
            and_(col(MediaFile.path_key) >= prefix, col(MediaFile.path_key) < upper),
        ),
    )


async def sync_definition(session: AsyncSession, media: MediaFile) -> None:
    """重算 ``definition`` (有效分辨率): 实测宽高优先 (VR 条目与 2D 分档不同), 回退文件名标记.

    实测宽高、手动立体排布、所属条目 (VR 状态) 与 path 任一变化后必须调用.
    """
    is_vr = False
    if media.metadata_id is not None:
        metadata = await session.get(Metadata, media.metadata_id)
        is_vr = metadata is not None and metadata.vr
    size = (
        VideoSize(width=media.video_width, height=media.video_height)
        if media.video_width is not None and media.video_height is not None
        else None
    )
    media.definition = effective_definition(
        size,
        file_phase_from_path(media.path)["definition"],
        is_vr=is_vr,
        manual_stereo_format=media.stereo_format,
    )


def file_phase_of(media: MediaFile) -> FilePhase:
    """从已落库列组装, 不再解析 path. 中字取判为中文的同目录关联字幕."""
    return FilePhase(
        mosaic=media.mosaic,
        has_subtitle=media.has_subtitle,
        definition=media.definition,
    )


def _record_parts[T](items: Sequence[T]) -> list[Sequence[T]]:
    """(fork) 再按撤销记录的批大小切."""
    return [items[at : at + BATCH_SIZE] for at in range(0, len(items), BATCH_SIZE)]


class MetadataFilesSummary(NamedTuple):
    file_count: int
    phase: FilePhaseSummary


class MediaFilePathWrite(NamedTuple):
    """改 path 的结果: 写入成功给出 updated, 目标被别的行占用则给出 occupant."""

    updated: MediaFile | None
    occupant: MediaFile | None


class MediaRepoMixin(RepositoryMixinBase):
    async def create_media_file(self, library_id: int, **updates: Unpack[MediaFileUpdates]) -> MediaFile:
        path = updates.get("path")
        if path is not None:
            updates["path"] = nfc_path(path)
        async with self._write_session() as session:
            media = MediaFile(library_id=library_id, path_key=path_key(path) if path is not None else "", **updates)
            _apply_path_phase(media)
            await sync_definition(session, media)
            session.add(media)
            await session.commit()
            await session.refresh(media)
            return media

    async def get_media_file(self, media_id: int) -> MediaFile | None:
        async with self._session() as session:
            return await session.get(MediaFile, media_id)

    async def get_media_file_by_path(self, path: str) -> MediaFile | None:
        async with self._session() as session:
            stmt = select(MediaFile).where(MediaFile.path == nfc_path(path))
            result = await session.exec(stmt)
            return result.first()

    async def get_valid(self, disk_paths: Iterable[str]) -> Sequence[MediaFile]:
        """路径按 ``chunks`` 分批 IN, 避开绑定变量上限. 比较前统一 NFC."""
        paths = [nfc_path(p) for p in disk_paths]
        if not paths:
            return []
        found: list[MediaFile] = []
        async with self._session() as session:
            for chunk in chunks(paths):
                stmt = select(MediaFile).where(col(MediaFile.path).in_(chunk))
                result = await session.exec(stmt)
                found.extend(result.all())
        return found

    async def get_invalid(self, disk_paths: Iterable[str], library_id: int | None = None) -> Sequence[MediaFile]:
        """library_id 须收窄到单库, 否则扫描 A 会误删 B.
        在 Python 做集合差, 禁止 SQL NOT IN: 分批 NOT IN 会把其它批里真实存在的路径误判为失效.
        """
        paths = [nfc_path(p) for p in disk_paths]
        if library_id is None and not paths:
            return []
        files = await self.list_media_files(library_id=library_id, limit=None)
        disk = frozenset(paths)
        if not disk:
            return files
        return [f for f in files if nfc_path(f.path) not in disk]

    async def list_duration_scope(
        self, library_id: int | None = None
    ) -> list[tuple[int, str, float | None, int | None]]:
        """补读视频信息的范围: (文件 id, 路径, 实际时长, 影片 id), 按 id 升序; 只取这几列, 不加载整行."""
        stmt = select(
            col(MediaFile.id), col(MediaFile.path), col(MediaFile.duration), col(MediaFile.metadata_id)
        ).order_by(col(MediaFile.id))
        if library_id is not None:
            stmt = stmt.where(col(MediaFile.library_id) == library_id)
        async with self._session() as session:
            rows = (await session.exec(stmt)).all()
        return [(i, path, duration, mid) for i, path, duration, mid in rows if i is not None]

    async def media_with_outdated_subtitles(
        self, rule_version: int, *, library_id: int | None = None, limit: int | None = None
    ) -> list[MediaFile]:
        """(fork) 有外挂字幕、中字结论不是 ``rule_version`` 这一版规则判的视频文件 (还没判定过的也算); 以及按旧的关联规则
        记成「没有外挂字幕」的 (``SUBTITLE_MATCH_VERSION``). 按 id 升序; 关了字幕发现的库不算."""
        stmt = (
            select(MediaFile)
            .join(Library, col(MediaFile.library_id) == col(Library.id))
            .where(
                func.json_array_length(col(Library.subtitle_extensions)) > 0,
                or_(
                    and_(
                        col(MediaFile.has_external_subtitle).is_(True),
                        func.coalesce(func.json_extract(col(MediaFile.subtitle_judgement), "$.rule_version"), 0)
                        != rule_version,
                    ),
                    and_(
                        col(MediaFile.has_external_subtitle).is_(False),
                        func.json_extract(col(MediaFile.subtitle_judgement), "$.rule_version").is_not(None),
                        func.coalesce(func.json_extract(col(MediaFile.subtitle_judgement), "$.match_version"), 1)
                        != SUBTITLE_MATCH_VERSION,
                    ),
                ),
            )
            .order_by(col(MediaFile.id))
        )
        if library_id is not None:
            stmt = stmt.where(col(MediaFile.library_id) == library_id)
        if limit is not None:
            stmt = stmt.limit(limit)
        async with self._session() as session:
            return list((await session.exec(stmt)).all())

    async def list_media_files(
        self,
        status: Iterable[MediaFileStatus] | None = None,
        limit: int | None = 50,
        offset: int = 0,
        search: str | None = None,
        library_id: int | None = None,
        sort_by: MediaSortField = MediaSortField.UPDATED_AT,
        order: SortOrder = SortOrder.DESC,
        metadata_ids: Sequence[int] | None = None,
        ids: Sequence[int] | None = None,
        *,
        has_subtitle: bool | None = None,
        mosaic: Mosaic | None = None,
        uncensored: bool | None = None,
        definition: str | None = None,
        content_type: ContentType | None = None,
    ) -> list[MediaFile]:
        """limit None 不分页, ids 分批 IN; 分页时不分批 (offset 与 limit 会按批重新计算). ids 为空列表时直接返回空."""
        id_list = list(ids) if ids is not None else None
        if id_list is not None and not id_list:
            return []
        async with self._session() as session:

            def apply_filters(stmt: SelectOfScalar[MediaFile], chunk: list[int] | None) -> SelectOfScalar[MediaFile]:
                if status is not None:
                    stmt = stmt.where(col(MediaFile.status).in_(status))
                if library_id is not None:
                    stmt = stmt.where(col(MediaFile.library_id) == library_id)
                if chunk is not None:
                    stmt = stmt.where(_in_ids(col(MediaFile.id), chunk))
                if metadata_ids is not None:
                    stmt = stmt.where(_in_ids(col(MediaFile.metadata_id), metadata_ids))
                if search:
                    pattern = contains_pattern(search)
                    stmt = stmt.where(
                        or_(
                            col(MediaFile.path).ilike(pattern, escape=LIKE_ESCAPE),
                            col(MediaFile.number).ilike(pattern, escape=LIKE_ESCAPE),
                        )
                    )
                return _apply_media_phase_filters(
                    stmt,
                    has_subtitle=has_subtitle,
                    mosaic=mosaic,
                    content_type=content_type,
                    uncensored=uncensored,
                    definition=definition,
                )

            if id_list is not None and limit is None:
                found: list[MediaFile] = []
                for chunk in chunks(id_list):
                    stmt = apply_filters(select(MediaFile), chunk)
                    result = await session.exec(stmt)
                    found.extend(result.all())
                return found

            stmt = apply_filters(select(MediaFile), id_list)
            stmt = (
                stmt.order_by(_order_clause(_MEDIA_SORT_COLUMNS[sort_by], order), col(MediaFile.id).asc())
                .offset(offset)
                .limit(limit)
            )
            result = await session.exec(stmt)
            return list(result.all())

    async def list_media_files_by_size(self, library_id: int, size: int) -> list[MediaFile]:
        """(fork) 这个库里大小正好是 ``size`` 字节的行 (认移动用)."""
        async with self._session() as session:
            stmt = select(MediaFile).where(col(MediaFile.library_id) == library_id, col(MediaFile.size) == size)
            return list((await session.exec(stmt)).all())

    async def list_media_files_under(self, library_id: int, root: str) -> list[MediaFile]:
        """返回 path 为 root 自身或其后代的该库媒体行; root 须为绝对路径, 不必仍在磁盘上.

        用持久化的 path_key 做 SQL 前缀匹配 (按路径段), 不为每次删除把整库读成 ORM 对象.
        SQL 只做候选筛选; 最终按 path_is_under 复核, 保持它与 ``Path`` 的边界语义一致.
        """
        stmt = _media_files_under_statement(library_id, root)
        async with self._session() as session:
            result = await session.exec(stmt)
            candidates = list(result.all())
        # path_key 字符串前缀是 Path(path_key) 的超集 (POSIX 双斜杠的 Path 语义不同), 复核不可省.
        return [media for media in candidates if path_is_under(media.path, root)]

    async def count_media_files(
        self,
        status: Iterable[MediaFileStatus] | None = None,
        search: str | None = None,
        library_id: int | None = None,
        *,
        has_subtitle: bool | None = None,
        mosaic: Mosaic | None = None,
        uncensored: bool | None = None,
        definition: str | None = None,
        content_type: ContentType | None = None,
    ) -> int:
        async with self._session() as session:
            base = select(MediaFile)
            if status is not None:
                base = base.where(col(MediaFile.status).in_(status))
            if library_id is not None:
                base = base.where(col(MediaFile.library_id) == library_id)
            if search:
                pattern = contains_pattern(search)
                base = base.where(
                    or_(
                        col(MediaFile.path).ilike(pattern, escape=LIKE_ESCAPE),
                        col(MediaFile.number).ilike(pattern, escape=LIKE_ESCAPE),
                    )
                )
            base = _apply_media_phase_filters(
                base,
                has_subtitle=has_subtitle,
                mosaic=mosaic,
                uncensored=uncensored,
                definition=definition,
                content_type=content_type,
            )
            stmt = select(count()).select_from(base.subquery())
            result = await session.exec(stmt)
            return result.one() or 0

    async def update_media_file(self, media_id: int, **updates: Unpack[MediaFileUpdates]) -> MediaFile | None:
        async with self._write_session() as session:
            media = await session.get(MediaFile, media_id)
            if media is None:
                return None
            # 显式赋值, 禁止 setattr; 字段集由 MediaFileUpdates 与 MediaFile 静态对齐.
            if "path" in updates:
                media.path = nfc_path(updates["path"])
                # 监控发现的改名 / CloudDrive 改前缀同样不能把版本与中字标记清掉.
                _apply_path_phase(media, keep_file_marks=True)
            if "number" in updates:
                media.number = updates["number"]
            if "oshash" in updates:
                media.oshash = updates["oshash"]
            if "size" in updates:
                media.size = updates["size"]
            if "duration" in updates:
                media.duration = updates["duration"]
            if "codec" in updates:
                media.codec = updates["codec"]
            if "status" in updates:
                media.status = updates["status"]
            if "metadata_id" in updates:
                media.metadata_id = updates["metadata_id"]
            if "video_width" in updates:
                media.video_width = updates["video_width"]
            if "video_height" in updates:
                media.video_height = updates["video_height"]
            if "video_frame_rate" in updates:
                media.video_frame_rate = updates["video_frame_rate"]
            if "stereo_format" in updates:
                media.stereo_format = updates["stereo_format"]
            if updates.keys() & {"path", "video_width", "video_height", "stereo_format", "metadata_id"}:
                await sync_definition(session, media)
            if "definition" in updates:
                media.definition = updates["definition"]
            if "has_external_subtitle" in updates:
                media.has_external_subtitle = updates["has_external_subtitle"]
            if "chinese_subtitle" in updates:
                media.chinese_subtitle = updates["chinese_subtitle"]
            if "subtitle_judgement" in updates:
                media.subtitle_judgement = updates["subtitle_judgement"]
            if "mosaic" in updates:
                media.mosaic = updates["mosaic"]
            if "file_marks_pending" in updates:  # (fork)
                media.file_marks_pending = updates["file_marks_pending"]
            media.updated_at = _utcnow()
            session.add(media)
            await session.commit()
            await session.refresh(media)
            return media

    async def set_media_stereo_format(self, ids: Sequence[int], stereo_format: StereoFormat | None) -> set[int]:
        """(fork) 批量写手动立体排布并重算有效分辨率, 同一个写事务; 返回写到的 id."""
        found: set[int] = set()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for chunk in chunks(list(unique_ids(ids))):
                for media in (await session.exec(select(MediaFile).where(col(MediaFile.id).in_(chunk)))).all():
                    assert media.id is not None
                    media.stereo_format = stereo_format
                    await sync_definition(session, media)
                    media.updated_at = _utcnow()
                    session.add(media)
                    found.add(media.id)
            await session.commit()
        return found

    async def update_media_file_path(
        self, media_id: int, path: str, library_id: int | None = None
    ) -> MediaFilePathWrite:
        """占用判定与改 path 同处一个事务, 目标已被另一行占用时不写并交回那一行.

        ``library_id`` 非空时同一事务里一并改所属库 (整理到别的库, 测试模式撤回).

        调用方先查后写会让两个会话都看到路径空闲, 后提交者撞上 media_files.path 的 UNIQUE,
        整个整理因此失败. 见 docs/dev/database.md.
        """
        target = nfc_path(path)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            result = await session.exec(select(MediaFile).where(col(MediaFile.path) == target))
            existing = result.first()
            if existing is not None and existing.id != media_id:
                return MediaFilePathWrite(updated=None, occupant=existing)
            media = await session.get(MediaFile, media_id)
            if media is None:
                return MediaFilePathWrite(updated=None, occupant=None)
            media.path = target
            if library_id is not None:
                media.library_id = library_id
            _apply_path_phase(media, keep_file_marks=True)
            await sync_definition(session, media)
            media.updated_at = _utcnow()
            session.add(media)
            await session.commit()
            await session.refresh(media)
            return MediaFilePathWrite(updated=media, occupant=None)

    async def delete_media_file(
        self,
        media_id: int,
        *,
        record: bool = True,
        moved: Sequence[tuple[Path, Path]] = (),
        duplicate: DuplicateOutcome | None = None,
    ) -> RemovedMediaFiles:
        """删一行; 不存在时返回空结果 (假值). 删后须交给 ``recheck_after_removal`` (见 ``RemovedMediaFiles``).

        这一行的整理意图记录同事务删掉: 意图表没有外键, 留着的记录在 id 复用后会被对账套到别的片上.
        ``record=False``: 整理 / 对账时程序自己换行或清失效行, 不记进修改记录.
        ``moved`` (fork): 删行之前挪进回收目录的 ``(原路径, 现路径)``, 恢复这条记录时先搬回来.
        ``duplicate`` (fork): 这次删除是一条重复审核的处理: 审核项同事务记为已处理, 进同一条修改记录, 恢复时一起退回待处理."""
        async with self._write_session() as session, staged(session) as records:
            media = await session.get(MediaFile, media_id)
            if media is None:
                return RemovedMediaFiles()
            metadata_id = media.metadata_id
            if record:  # (fork)
                name = PurePath(media.path).name
                entry = records.new(
                    kind="media_delete",
                    title=f"重复审核 ({duplicate.label}): {name}" if duplicate else f"删除文件记录: {name}",
                    action="delete",
                    entity="media_files",
                    entity_id=media_id,
                )
                await entry.capture("media_files", [media_id])
                if moved:
                    entry.payload["moved"] = [[str(a), str(b)] for a, b in moved]
            record_media(media.id, media.created_at)  # (fork)
            await session.delete(media)
            await session.exec(sqla_delete(OrganizeIntent).where(col(OrganizeIntent.media_file_id) == media_id))
            if duplicate is not None:  # (fork) 删行时外键置空已进了前像, 状态和路径跟着记
                await session.flush()
                if review := await session.get(DuplicateReview, duplicate.review_id, populate_existing=True):
                    review.status = DuplicateReviewStatus.RESOLVED
                    review.resolution = duplicate.resolution
                    review.approved_other_ids = None
                    review.path = duplicate.path or review.path
                    review.other_path = duplicate.other_path or review.other_path
                    review.updated_at = _utcnow()
                    session.add(review)
            if record:
                await entry.stage()
            await records.commit()
            return RemovedMediaFiles(1, frozenset({metadata_id}) if metadata_id is not None else frozenset())

    async def batch_delete_media_files(self, media_ids: Sequence[int]) -> tuple[RemovedMediaFiles, int]:
        """按 id 批量删除记录, 返回 ``(删掉的行, 不存在的 id 数)``; 整个批次只提交一次. 整理意图记录同事务删 (同 ``delete_media_file``)."""
        ids = unique_ids(media_ids)
        if not ids:
            return RemovedMediaFiles(), 0
        deleted = 0
        metadata_ids: set[int] = set()
        async with self._write_session() as session, staged(session) as records:
            batch = new_batch() if len(ids) > BATCH_SIZE else None
            for chunk in (part for size in chunks(ids) for part in _record_parts(size)):
                doomed = await session.exec(
                    select(col(MediaFile.id), col(MediaFile.created_at), col(MediaFile.path)).where(
                        col(MediaFile.id).in_(chunk)
                    )
                )
                rows = doomed.all()
                if not rows:
                    continue
                found = [path for _, _, path in rows]
                for row_id, created, _ in rows:
                    record_media(row_id, created)  # (fork)
                entry = records.new(
                    kind="media_delete",
                    title=f"删除文件记录: {PurePath(found[0]).name}"
                    if len(found) == 1
                    else f"删除文件记录 {len(found)} 条",
                    action="delete",
                    entity="media_files",
                    batch=batch,
                )
                await entry.capture("media_files", chunk)
                result = await session.exec(
                    sqla_delete(MediaFile).where(col(MediaFile.id).in_(chunk)).returning(col(MediaFile.metadata_id))
                )
                rows = result.all()
                deleted += len(rows)
                metadata_ids.update(row[0] for row in rows if row[0] is not None)
                await session.exec(sqla_delete(OrganizeIntent).where(col(OrganizeIntent.media_file_id).in_(chunk)))
                await entry.stage()
            await records.commit()
        return RemovedMediaFiles(deleted, frozenset(metadata_ids)), len(ids) - deleted

    async def count_media_by_metadata_ids(self, metadata_ids: Sequence[int]) -> dict[int, int]:
        """无关联的 id 不出现在结果中."""
        ids = [i for i in metadata_ids if i]
        if not ids:
            return {}
        counts: dict[int, int] = {}
        async with self._session() as session:
            for part in chunks(list(dict.fromkeys(ids))):
                stmt = (
                    select(col(MediaFile.metadata_id), func.count())
                    .where(col(MediaFile.metadata_id).in_(part))
                    .group_by(col(MediaFile.metadata_id))
                )
                counts.update((mid, n) for mid, n in (await session.exec(stmt)).all() if mid is not None)
        return counts

    async def summarize_media_by_metadata(self, metadata: Sequence[Metadata]) -> dict[int, MetadataFilesSummary]:
        """每个入参条目都有结果: 相位由条目类型与挂载文件合成, 没有文件的条目 file_count 为 0."""
        entry_types = {m.id: m.content_type for m in metadata if m.id is not None}
        if not entry_types:
            return {}
        async with self._session() as session:
            stmt = select(MediaFile).where(col(MediaFile.metadata_id).in_(list(entry_types)))
            result = await session.exec(stmt)
            grouped: dict[int, list[FilePhase]] = {}
            for media in result.all():
                if media.metadata_id is None:
                    continue
                grouped.setdefault(media.metadata_id, []).append(file_phase_of(media))
        return {
            mid: MetadataFilesSummary(
                file_count=len(grouped.get(mid, [])),
                phase=summarize_file_phases(grouped.get(mid, []), content_type),
            )
            for mid, content_type in entry_types.items()
        }

    async def get_media_by_metadata_id(self, metadata_id: int) -> list[MediaFile]:
        """按入库顺序 (id 升序) 返回条目的文件.

        顺序是契约的一部分: 组装给播放源的快照按这个顺序排列, 来源据此决定列表顺序与默认选中的
        那一条. 不排序时得到的是 SQLite 的扫描顺序, 同一个条目可能换一条默认流.
        """
        async with self._session() as session:
            stmt = select(MediaFile).where(MediaFile.metadata_id == metadata_id).order_by(col(MediaFile.id))
            result = await session.exec(stmt)
            return list(result.all())
