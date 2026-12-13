from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db import TaskType
from ..library import MEDIA_EXTENSIONS, InventoryStore, LibraryHit, LibraryScan, OrphanScan, scan_inventory
from ..library.rules import POINTER_EXTENSIONS
from ..media.video_probe import probe_video_size
from ..parsing import effective_definition, parse_file_info
from ..utils.path import nfc_path, path_is_under, path_key
from ..utils.threads import path_exists, path_is_dir
from ._common import judge_external_subtitle, register_media_file
from .duration_review import check_durations
from .models import RefreshPayload, RefreshResult, ScanMode, ScrapePayload
from .protocol import FollowupTask, TaskHandler, TaskResult
from .scan_duplicates import refresh_scan_only_alerts, related_library_ids
from .scrape import alert_sink

if TYPE_CHECKING:
    from ..config import VideoInfoConfig
    from ..db.models import Library, MediaFile
    from ..db.repo_types import MediaFileUpdates
    from ..db.repository import Repository

logger = structlog.get_logger()

_WALK_LOG_EVERY = 500


class RefreshHandler(TaskHandler[RefreshPayload, RefreshResult]):
    """扫描增删 MediaFile; 整库范围时顺带把清理清单写入清单存放."""

    def __init__(
        self,
        repo: Repository,
        media_extensions: Sequence[str] | None = None,
        inventory_store: InventoryStore | None = None,
        *,
        video_info: VideoInfoConfig | None = None,
    ):
        super().__init__(payload_t=RefreshPayload, result_t=RefreshResult)
        self._repo = repo
        self._media_extensions = frozenset(media_extensions) if media_extensions else MEDIA_EXTENSIONS
        self._inventory_store = inventory_store
        self._video_info = video_info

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
                            existing_by_path[file_key], hit, duration_changed, library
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
            duplicates=duplicates,
        )

        return TaskResult(
            True,
            result=RefreshResult(added=added, removed=removed, scrape=scrape, duplicates=duplicates),
            followups=followups,
        )

    async def _sync_media_file(
        self, media: MediaFile, hit: LibraryHit, duration_changed: set[int], library: Library | None
    ) -> int:
        updates: MediaFileUpdates = {}
        # 字幕随遍历已建好索引 (hit.subtitles); 没有 (None) 时 judge_external_subtitle 自行列同目录.
        # 字幕文件与规则都没变时沿用库里的判定记录, 不重读.
        if library is not None:
            state = await judge_external_subtitle(
                hit.path, library.subtitle_extensions, previous=media.subtitle_judgement, files=hit.subtitles
            )
            updates.update(state.changes_for(media))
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
        return int(updated is not None and bool(updates.keys() & {"has_external_subtitle", "chinese_subtitle"}))
