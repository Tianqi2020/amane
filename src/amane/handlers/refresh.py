import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..db import TaskType
from ..library import MEDIA_EXTENSIONS, InventoryStore, LibraryHit, LibraryScan, OrphanScan, scan_inventory
from ..library.rules import POINTER_EXTENSIONS
from ..library.subtitle_judgement import SubtitleOutcome
from ..media.video_probe import probe_video_size
from ..parsing import effective_definition, parse_file_info
from ..parsing.subtitle_language import SubtitleVerdict
from ..utils.path import nfc_path, path_is_under, path_key
from ..utils.threads import path_exists, path_is_dir
from ._common import ExternalSubtitleState, judge_external_subtitle, register_media_file
from .duration_review import check_durations
from .file_marks import auto_marks_ineligible_reason
from .models import FileMarksPayload, RefreshPayload, RefreshResult, ScanMode, ScrapePayload
from .protocol import FollowupTask, TaskHandler, TaskResult
from .scan_duplicates import refresh_scan_only_alerts, related_library_ids
from .scrape import alert_sink

if TYPE_CHECKING:
    from ..config import FileMarksConfig, VideoInfoConfig
    from ..db.models import Library, MediaFile
    from ..db.repo_types import MediaFileUpdates
    from ..db.repository import Repository

logger = structlog.get_logger()

_WALK_LOG_EVERY = 500
FILE_MARKS_PRIORITY = -1  # (fork) 自动更新文件标记不抢刮削 / 整理的位置


def chinese_subtitle_files(record: Mapping[str, Any] | None) -> list[str]:
    """判定记录里判为中文的字幕文件路径."""
    if record is None:
        return []
    return [str(item["path"]) for item in record.get("files", []) if item.get("verdict") == "chinese"]


SIZE_STABLE_FLOOR_SECONDS = 2
"""库里上次记录的 size 与现在一致时, 修改时间距今超过这个下限就算稳定 (不必等满 ``settle_seconds``)."""


def subtitle_still_settling(
    record: Mapping[str, Any],
    settle_seconds: int,
    *,
    previous: Mapping[str, Any] | None = None,
    now_ns: int | None = None,
) -> bool:
    """记录里有字幕文件还在复制 / 写入: 最近 ``settle_seconds`` 秒内改过; 修改时间在未来 (时钟不一致) 不算.

    复制中的文件每写一块 mtime 就刷新, 复制完才会稳定; 复制工具事后把 mtime 改回原值的, 复制期间的 mtime
    仍是新的, 同样会被等到. 例外 (size 稳定): ``previous`` (库里上次的判定记录) 里同一路径的 size 与现在一致,
    且修改时间距今已超过 ``SIZE_STABLE_FLOOR_SECONDS``, 就算稳定 -- 文件在长大 (复制中) 时 size 一定对不上.
    取舍: 只比 size, 不读内容; 同 size 改写中途被判稳定的概率可以忽略, 判错一次也只是多更新一次标记.
    """
    if settle_seconds <= 0:
        return False
    now = time.time_ns() if now_ns is None else now_ns
    window = settle_seconds * 1_000_000_000
    floor = SIZE_STABLE_FLOOR_SECONDS * 1_000_000_000
    recorded = {
        item.get("path"): item.get("size") for item in (previous or {}).get("files", []) if isinstance(item, Mapping)
    }
    for item in record.get("files", []):
        mtime = item.get("mtime_ns")
        if not isinstance(mtime, int) or not 0 <= now - mtime < window:
            continue
        size = item.get("size")
        if size is not None and recorded.get(item.get("path")) == size and now - mtime >= floor:
            continue
        return True
    return False


def has_unreadable_subtitle(record: Mapping[str, Any] | None) -> bool:
    """判定记录里有读不出的字幕文件 (读失败不等于「没有中字」, 不能据此改 NFO 与角标)."""
    if record is None:
        return False
    return record.get("outcome") == SubtitleOutcome.UNREADABLE or any(
        item.get("verdict") == SubtitleVerdict.UNREADABLE.value for item in record.get("files", [])
    )


def subtitle_check_unreliable(record: Mapping[str, Any] | None) -> bool:
    """判定记录是「读不出」或「库关闭了字幕发现」: 生效值为假只是没读到, 自动更新不能据此去掉标记."""
    return has_unreadable_subtitle(record) or (record is not None and record.get("outcome") == SubtitleOutcome.DISABLED)


class _ScanMarks:
    """一次扫描里自动更新文件标记的收集: 要排的任务与推迟 (字幕还在写入或暂时读不出) 的个数."""

    __slots__ = ("deferred", "payloads")

    def __init__(self) -> None:
        self.payloads: list[FileMarksPayload] = []
        self.deferred = 0


class RefreshHandler(TaskHandler[RefreshPayload, RefreshResult]):
    """扫描增删 MediaFile; 整库范围时顺带把清理清单写入清单存放."""

    def __init__(
        self,
        repo: Repository,
        media_extensions: Sequence[str] | None = None,
        inventory_store: InventoryStore | None = None,
        *,
        video_info: VideoInfoConfig | None = None,
        file_marks: FileMarksConfig | None = None,
    ):
        super().__init__(payload_t=RefreshPayload, result_t=RefreshResult)
        self._repo = repo
        self._media_extensions = frozenset(media_extensions) if media_extensions else MEDIA_EXTENSIONS
        self._inventory_store = inventory_store
        self._video_info = video_info
        self._file_marks = file_marks

    async def handle(self, payload: RefreshPayload) -> TaskResult[RefreshResult]:
        scan_dir = Path(payload.path)
        if not await path_is_dir(scan_dir):
            return TaskResult(success=False, error=f"不是目录: {payload.path}")

        library = await self._repo.get_library(payload.library_id)
        scan = LibraryScan(
            patterns=payload.patterns,
            trailer_pattern=library.trailer_pattern if library is not None else None,
            blacklist_patterns=library.blacklist_patterns if library is not None else None,
            min_file_size=library.min_file_size if library is not None else 0,
            media_extensions=self._media_extensions,
            subtitle_extensions=library.subtitle_extensions if library is not None else None,
        )

        added = removed = scrape = subtitles = 0
        duration_changed: set[int] = set()
        marks = _ScanMarks()

        existing = await self._repo.list_media_files(library_id=payload.library_id, limit=None)
        existing_by_path = {nfc_path(f.path): f for f in existing}

        if payload.scan:
            want_add = ScanMode.add in payload.scan
            want_remove = ScanMode.remove in payload.scan
            recursive = payload.recursive is not False
            # 仅 remove 时逐条检查库内记录, 不遍历磁盘树.
            seen: set[str] | None = set() if want_add and want_remove else None

            # 扫描磁盘并注册未见过的媒体.
            if want_add:
                logger.info("scan walking started", path=payload.path)
                walked = 0
                library_root = Path(library.path) if library is not None else scan_dir
                # 与清理清单共用一趟遍历: 媒体命中用于增删, 无效文件与空目录顺手进清单.
                inventory = await scan_inventory(
                    scan_dir,
                    library_id=payload.library_id,
                    library_root=library_root,
                    recursive=recursive,
                    patterns=payload.patterns or [],
                    scan=scan,
                    collect_media=True,
                    orphan_scan=(
                        OrphanScan.from_library(
                            library_root=library_root,
                            scope_dir=scan_dir,
                            subtitle_extensions=library.subtitle_extensions,
                            trailer_pattern=library.trailer_pattern,
                            patterns=payload.patterns or [],
                            media_extensions=self._media_extensions,
                            protected_dirs=[Path(p) for p in await self._repo.list_discarded_video_dirs()],
                        )
                        if library is not None
                        else None
                    ),
                )
                if library is not None and self._inventory_store is not None and inventory.scope_path is None:
                    # 子目录范围的巡检不代表整库, 因此不覆盖面板用的清单.
                    self._inventory_store.put(inventory)
                for hit in inventory.media_hits:
                    file_path = hit.path
                    file_key = nfc_path(str(file_path))
                    walked += 1
                    if seen is not None:
                        seen.add(file_key)
                    if walked % _WALK_LOG_EVERY == 0:
                        logger.info("scan walking", path=payload.path, seen=walked, added=added)
                    if file_key not in existing_by_path:
                        media = await register_media_file(
                            self._repo, payload.library_id, file_path, library=library, scan_hit=hit
                        )
                        existing_by_path[file_key] = media
                        added += 1
                    else:
                        subtitles += await self._sync_media_file(
                            existing_by_path[file_key], hit, duration_changed, library, marks
                        )
                if added:
                    logger.info("new files discovered", path=payload.path, count=added)

            if want_remove:
                if seen is not None:
                    # 遍历只覆盖指定范围, 范围外未命中的记录不参与差集.
                    scope_key = path_key(scan_dir)
                    missing = [
                        f
                        for f in existing
                        if nfc_path(f.path) not in seen
                        and path_is_under(f.path, scan_dir)
                        and (recursive or path_key(Path(f.path).parent) == scope_key)
                    ]
                else:
                    missing = []
                    for f in existing:
                        still_there = await path_exists(Path(f.path))
                        if not still_there:
                            missing.append(f)
                if missing:
                    logger.info("remove invalid db entries", count=len(missing))
                    for media in missing:
                        assert media.id is not None
                        # 路径已被整理改走、或有未收尾整理意图的行不删 (同一写事务里核对).
                        if gone := await self._repo.delete_missing_media_file(media.id, media.path):
                            removed += gone.count
                            duration_changed.update(gone.metadata_ids)  # 副本少了一份: 剩下的分段重新判

        if duration_changed and self._video_info is not None:
            # 时长变了 (补读到 / 内容换了作废) 的影片重新核对片长.
            try:
                await check_durations(self._repo, self._video_info, sorted(duration_changed))
            except Exception:
                logger.warning("duration check after scan failed", exc_info=True)

        media_files = await self._repo.list_media_files(
            library_id=payload.library_id, status=payload.scrape, limit=None
        )

        # 扇出 SCRAPE; 只描述后继, 由完成事务创建. 扫描范围不限于本次目录 (按库内状态挑文件),
        # 已有排队或运行中刮削的文件跳过, 否则连续提交多个目录的扫描会给上一批还在排队的文件重复派发.
        busy = await self._repo.active_exclusive_ids(
            (TaskType.SCRAPE,), "media_file_id", [f.id for f in media_files if f.id is not None]
        )
        followups = []
        for f in media_files:
            if f.id in busy:
                continue
            parsed = parse_file_info(f.path)
            assert f.id is not None
            assert parsed.number is not None
            followups.append(
                FollowupTask(
                    key=f"scrape:{f.id}",
                    task_type=TaskType.SCRAPE,
                    payload=ScrapePayload(
                        media_file_id=f.id,
                        number=parsed.number,
                        content_type=parsed.content_type,
                        use_cache=payload.use_cache,
                    ).model_dump(mode="json"),
                )
            )
            scrape += 1

        # (fork) 更新模式: 已整理影片的中字生效值变了, 排一个更新文件标记; 同一视频已有排队 / 运行中的合并成一个.
        followups.extend(
            FollowupTask(
                key=f"file_marks:{mark.media_file_id}",
                task_type=TaskType.FILE_MARKS,
                payload=mark.model_dump(mode="json"),
                priority=FILE_MARKS_PRIORITY,
            )
            for mark in marks.payloads
        )

        # 只扫描的库: 同番号只提醒, 不影响扫描结果; 会整理的库由整理阶段的查重管.
        duplicates = (
            await refresh_scan_only_alerts(self._repo, alert_sink(), related_library_ids(library)) if library else 0
        )

        logger.info(
            "scan completed",
            path=payload.path,
            added=added,
            removed=removed,
            scrape=scrape,
            subtitles=subtitles,
            file_marks=len(marks.payloads),
            file_marks_deferred=marks.deferred,
            duplicates=duplicates,
        )

        return TaskResult(
            True,
            result=RefreshResult(
                added=added,
                removed=removed,
                scrape=scrape,
                file_marks=len(marks.payloads),
                file_marks_deferred=marks.deferred,
                duplicates=duplicates,
            ),
            followups=followups,
        )

    async def _auto_file_marks(
        self, media: MediaFile, state: ExternalSubtitleState, library: Library
    ) -> tuple[FileMarksPayload | None, bool]:
        """(fork) 中字生效值变了且开着自动更新时: 返回 (要排的任务, 是否先不记录这次变化).

        只管已整理且库里有 NFO 的视频 (入库模式不在这里); 字幕还在复制时 (修改时间太新) 不记录变化,
        留到下次扫描, 否则判定结果会被记下, 之后「值没变」就再也触发不了.
        字幕读不出 (含任一份读失败) 同样推迟; 库关闭字幕发现 (``disabled``) 不排任务.
        """
        config = self._file_marks
        previous, current = media.has_subtitle, state.has_subtitle
        if config is None or not config.auto_update or previous == current or media.id is None:
            return None, False
        reason = await auto_marks_ineligible_reason(self._repo, media, library)
        if reason is not None:
            logger.debug("auto file marks not applicable", media_file_id=media.id, path=media.path, reason=reason)
            return None, False
        if subtitle_check_unreliable(state.judgement):
            if has_unreadable_subtitle(state.judgement):
                # 读字幕偶发失败 (网络盘抖动等) 会让生效值从有变无: 不记录这次变化, 下次扫描再试, 不能据此去掉 NAS 上的标记.
                logger.warning("auto file marks deferred, subtitle unreadable", media_file_id=media.id, path=media.path)
                return None, True
            # 库关闭了字幕发现: 生效值照常更新 (角标随之熄灭), 但不自动改 NFO 与图片.
            logger.info("auto file marks skipped, subtitle detection disabled", media_file_id=media.id, path=media.path)
            return None, False
        if subtitle_still_settling(state.judgement, config.settle_seconds, previous=media.subtitle_judgement):
            logger.info(
                "auto file marks deferred, subtitle still being written",
                media_file_id=media.id,
                path=media.path,
                settle_seconds=config.settle_seconds,
            )
            return None, True
        files = chinese_subtitle_files(state.judgement if current else media.subtitle_judgement)
        label = {True: "有中字", False: "无中字"}
        reason = f"扫描发现中字生效值 {label[previous]} → {label[current]}" + (
            f" (字幕: {', '.join(Path(f).name for f in files)})" if files else ""
        )
        logger.info(
            "auto file marks queued",
            media_file_id=media.id,
            path=media.path,
            previous=previous,
            current=current,
            subtitle_files=files,
        )
        return (
            FileMarksPayload(
                media_file_id=media.id, previous=previous, current=current, subtitle_files=files, reason=reason
            ),
            False,
        )

    async def _sync_media_file(
        self,
        media: MediaFile,
        hit: LibraryHit,
        duration_changed: set[int],
        library: Library | None,
        marks: _ScanMarks,
    ) -> int:
        updates: MediaFileUpdates = {}
        mark: FileMarksPayload | None = None
        # 字幕随遍历已建好索引 (hit.subtitles); 没有 (None) 时 judge_external_subtitle 自行列同目录.
        # 字幕文件与规则都没变时沿用库里的判定记录, 不重读.
        if library is not None:
            state = await judge_external_subtitle(
                hit.path, library.subtitle_extensions, previous=media.subtitle_judgement, files=hit.subtitles
            )
            changes = state.changes_for(media)
            mark, defer = await self._auto_file_marks(media, state, library) if changes else (None, False)
            if defer:
                marks.deferred += 1
            else:
                updates.update(changes)
        if media.size != hit.size and (hit.size is not None or hit.path.suffix.lower() in POINTER_EXTENSIONS):
            updates["size"] = hit.size
        if media.video_height is None or "size" in updates:
            # 补读尚无实测值的行, 并在文件大小变了 (内容换了) 时重读; 读不出时保持原值, 下次扫描再试一次, 不另做失败缓存.
            if "size" in updates:
                updates["duration"] = None  # 内容换了: 旧片长作废, 重读成功再覆盖
            video_size = await probe_video_size(hit.path)
            if video_size is not None:
                updates["video_width"] = video_size.width
                updates["video_height"] = video_size.height
                updates["video_frame_rate"] = video_size.frame_rate
                if video_size.duration is not None:
                    updates["duration"] = video_size.duration
        if "video_height" not in updates and media.video_height is None and media.definition is not None:
            # 无实测值时有效分辨率取文件名标记, 文件名变化后复核; 有实测值的行不随文件名变化.
            definition = effective_definition(None, parse_file_info(hit.path).definition)
            if definition != media.definition:
                updates["definition"] = definition
        if not updates:
            return 0
        if "duration" in updates and updates["duration"] != media.duration and media.metadata_id is not None:
            duration_changed.add(media.metadata_id)
        assert media.id is not None
        updated = await self._repo.update_media_file(media.id, **updates)
        if mark is not None and updated is not None:
            marks.payloads.append(mark)
        return int(updated is not None and bool(updates.keys() & {"has_external_subtitle", "chinese_subtitle"}))
