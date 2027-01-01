import contextlib
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import task_issues  # (fork)
from ..db import TaskType
from ..db.models import TaskErrorKind  # (fork)
from ..library import (
    MEDIA_EXTENSIONS,
    InventoryStore,
    LibraryFileKind,
    LibraryHit,
    LibraryScan,
    OrphanScan,
    scan_inventory,
)
from ..library.cleanup import JunkKind, classify_junk
from ..library.rules import POINTER_EXTENSIONS
from ..library.subtitle_judgement import SubtitleOutcome, is_read_error
from ..media.video_probe import probe_video_size
from ..parsing import effective_definition, parse_file_info
from ..utils.path import nfc_path, path_is_under, path_key
from ..utils.threads import path_is_dir, read_in_thread
from ._common import (
    ExternalSubtitleState,
    find_moved_row,
    judge_external_subtitle,
    path_number,
    register_media_file,
)
from .duration_review import check_durations
from .file_marks import auto_marks_ineligible_reason
from .missing_files import RemovalBasis, judge_missing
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


def subtitle_detection_disabled(record: Mapping[str, Any] | None) -> bool:
    """判定记录是「库关闭了字幕发现」: 生效值为假只是没去找."""
    return record is not None and record.get("outcome") == SubtitleOutcome.DISABLED


def chinese_file_read_failed(record: Mapping[str, Any] | None, chinese_paths: Sequence[str]) -> bool:
    """上次判成中文的那几份字幕, 这次有没有因读文件出错 (``OSError``) 而读不出.

    只有这种情况才是「没读到」, 不能据此去掉中字标记; 空文件 / 编码不支持 / 二进制是确定结论, 照常采用.
    """
    if record is None or not chinese_paths:
        return False
    paths = set(chinese_paths)
    return any(is_read_error(item) and item.get("path") in paths for item in record.get("files", []))


def subtitle_rules_changed(previous: Mapping[str, Any] | None, current: Mapping[str, Any]) -> bool:
    """这次判定与上次的口径不同 (库刚关闭 / 重新开启字幕发现、字幕扩展名改了、判定规则版本变了).

    此时生效值的变化来自规则, 不是 NAS 上的文件变了, 只改库不排任务: 否则会给库里所有有中字的片改写从没变过的文件.
    判断只看上次与这次的记录 (outcome 为 disabled、规则版本、扩展名集合), 不用另存状态; 旧记录没有扩展名键时不算变.
    """
    if previous is None:
        return False
    if previous.get("outcome") == SubtitleOutcome.DISABLED or current.get("outcome") == SubtitleOutcome.DISABLED:
        return True
    if previous.get("rule_version") != current.get("rule_version"):
        return True
    return "extensions" in previous and previous["extensions"] != current.get("extensions")


@read_in_thread
def _is_ruled_out(path: Path, scope: Path, scan: LibraryScan) -> bool:
    """文件还在、扫描 ``scope`` 却没命中: 是不是被库规则, 或遍历不进入的目录排除的."""
    if scan.classify(path) is not LibraryFileKind.MEDIA:
        return True
    return any(
        classify_junk(parent, is_dir=True) is JunkKind.VETO
        for parent in path.parents
        if parent != scope and path_is_under(parent, scope)
    )


def path_number_fill(media: MediaFile, path: Path) -> MediaFileUpdates:
    """(fork) 登记时还没写番号的行, 扫描时按文件名补上."""
    if media.number is None and (number := path_number(path)) is not None:
        return {"number": number}
    return {}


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
        if library is None:  # (fork) 库刚被删: 别往下写到外键出错
            return TaskResult(
                success=False,
                error=f"媒体库 {payload.library_id} 不存在",
                error_kind=TaskErrorKind.TARGET_MISSING,
            )
        scan = LibraryScan(
            patterns=payload.patterns,
            trailer_pattern=library.trailer_pattern if library is not None else None,
            blacklist_patterns=library.blacklist_patterns if library is not None else None,
            min_file_size=library.min_file_size if library is not None else 0,
            media_extensions=self._media_extensions,
            subtitle_extensions=library.subtitle_extensions if library is not None else None,
        )

        added = removed = scrape = subtitles = kept_missing = 0
        duration_changed: set[int] = set()
        marks = _ScanMarks()

        existing = await self._repo.list_media_files(library_id=payload.library_id, limit=None)
        existing_by_path = {nfc_path(f.path): f for f in existing}
        recursive = payload.recursive is not False
        scope_key = path_key(scan_dir)

        if payload.scan:
            want_add = ScanMode.add in payload.scan
            want_remove = ScanMode.remove in payload.scan
            # 仅 remove 时逐条检查库内记录, 不遍历磁盘树.
            seen: set[str] | None = set() if want_add and want_remove else None

            # 扫描磁盘并注册未见过的媒体.
            if want_add:
                logger.info("scan walking started", path=payload.path)
                walked = 0
                # (fork) 额外文件夹按它自己的根算相对路径; 清理清单只登记主文件夹 (清单按库只存一份).
                library_root = Path(library.root_for(scan_dir)) if library is not None else scan_dir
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
                if (
                    library is not None
                    and self._inventory_store is not None
                    and inventory.scope_path is None
                    and path_key(library_root) == path_key(library.path)
                ):
                    # 子目录范围的巡检不代表整库, 因此不覆盖面板用的清单.
                    self._inventory_store.put(inventory)
                hit_paths = {nfc_path(str(hit.path)) for hit in inventory.media_hits}
                # (fork) 只改了大小写的路径 (不分大小写的盘): 仍是同一个文件, 改原来的行, 不另建一行.
                renamed = {path_key(path): media for path, media in existing_by_path.items() if path not in hit_paths}
                for hit in inventory.media_hits:
                    file_path = hit.path
                    file_key = nfc_path(str(file_path))
                    walked += 1
                    if seen is not None:
                        seen.add(file_key)
                    if walked % _WALK_LOG_EVERY == 0:
                        logger.info("scan walking", path=payload.path, seen=walked, added=added)
                    if file_key not in existing_by_path and (old := renamed.pop(path_key(file_path), None)) is not None:
                        assert old.id is not None
                        write = await self._repo.update_media_file_path(old.id, str(file_path))
                        if write.updated is not None:
                            existing_by_path[file_key] = write.updated
                    if file_key not in existing_by_path:
                        # (fork, Q506) 换了目录的同一个文件: 改原来那一行的路径, 不删一行建一行.
                        old = await find_moved_row(self._repo, library, file_path, hit.size)
                        if old is not None:
                            assert old.id is not None
                            write = await self._repo.update_media_file_path(old.id, str(file_path))
                            if write.updated is not None:
                                existing_by_path[file_key] = write.updated
                                existing = [f for f in existing if f.id != old.id]  # 已不在原路径, 不参与下面的移除
                                if old.metadata_id is not None:
                                    duration_changed.add(old.metadata_id)  # 副本分组看目录: 换目录后重判片长
                                logger.info(
                                    "moved file followed", src=old.path, dest=str(file_path), media_file_id=old.id
                                )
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
                    missing = [
                        f
                        for f in existing
                        if nfc_path(f.path) not in seen
                        and path_is_under(f.path, scan_dir)
                        and (recursive or path_key(Path(f.path).parent) == scope_key)
                    ]
                else:
                    missing = existing
                # (fork) 读不到的不算失效 (网络盘断开时整库都看不到); 用户点名移除, 不限数量.
                verdict = await judge_missing(library, missing, total=len(existing), basis=RemovalBasis.REQUESTED)
                missing = verdict.removable
                if seen is not None:
                    # 文件在、遍历却没命中: 确实被库规则排除的照旧移除, 仍是媒体的保留. 「没有读取失败」不说明遍历完整:
                    # 遍历时露出空挂载点、核对前又挂回, 整库都是这种情形.
                    unseen = 0
                    seen_keys = {path_key(path) for path in seen}
                    for f in verdict.present:
                        # 同一个文件已按现在的大小写登记着另一行, 或被规则排除.
                        if path_key(f.path) in seen_keys or await _is_ruled_out(Path(f.path), scan_dir, scan):
                            missing.append(f)
                        else:
                            unseen += 1
                    if unseen:
                        logger.warning(
                            "scan walk missed existing files, kept in db",
                            library_id=payload.library_id,
                            path=payload.path,
                            count=unseen,
                        )
                if verdict.held:
                    kept_missing = len(verdict.held)
                    logger.warning(
                        "missing files kept in db",
                        library_id=payload.library_id,
                        path=payload.path,
                        held=kept_missing,
                        total=len(existing),
                        reasons=verdict.reasons,
                    )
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
            except Exception as exc:
                task_issues.warn("扫描后的片长核对", f"{len(duration_changed)} 部影片", exc)
                logger.warning("duration check after scan failed", exc_info=True)

        media_files = await self._repo.list_media_files(
            library_id=payload.library_id, status=payload.scrape, limit=None
        )
        # 候选范围与扫描范围一致: 递归含子孙目录, 非递归仅直属文件.
        media_files = [
            f
            for f in media_files
            if path_is_under(f.path, scan_dir) and (recursive or path_key(Path(f.path).parent) == scope_key)
        ]

        # 扇出 SCRAPE; 只描述后继, 由完成事务创建. 候选限定在本次扫描范围内 (按库内状态挑文件),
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

        # (fork) 整库扫描 (范围是主文件夹) 时, 额外文件夹各排一次同样的扫描.
        if library is not None and library.extra_paths and path_key(scan_dir) == path_key(library.path):
            followups.extend(
                FollowupTask(
                    key=f"refresh:{payload.library_id}:{path_key(root)}",
                    task_type=TaskType.REFRESH,
                    payload=payload.model_copy(update={"path": root}).model_dump(mode="json"),
                )
                for root in library.extra_paths
            )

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
            kept_missing=kept_missing,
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
                kept_missing=kept_missing,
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
        规则变了 (库关闭 / 重开字幕发现、扩展名改了、判定规则版本变了) 只改库不排任务, 见 ``subtitle_rules_changed``.
        字幕偶发读失败 (``OSError``) 只在「上次判成中文的那份这次读不出」(有→无) 时推迟;
        无→有时已有一份读得出的中文字幕, 其余读不出的不影响; 空文件 / 编码不支持 / 二进制是确定结论, 不推迟.
        """
        config = self._file_marks
        previous, current = media.has_subtitle, state.has_subtitle
        if config is None or not config.auto_update or previous == current or media.id is None:
            return None, False
        reason = await auto_marks_ineligible_reason(self._repo, media, library)
        if reason is not None:
            logger.debug("auto file marks not applicable", media_file_id=media.id, path=media.path, reason=reason)
            return None, False
        if subtitle_rules_changed(media.subtitle_judgement, state.judgement):
            logger.info(
                "auto file marks skipped, subtitle rules changed",
                media_file_id=media.id,
                path=media.path,
                previous=previous,
                current=current,
            )
            return None, False
        if not current and chinese_file_read_failed(state.judgement, chinese_subtitle_files(media.subtitle_judgement)):
            # 读字幕偶发失败 (网络盘抖动等) 会让生效值从有变无: 不记录这次变化, 下次扫描再试, 不能据此去掉 NAS 上的标记.
            logger.warning("auto file marks deferred, subtitle unreadable", media_file_id=media.id, path=media.path)
            return None, True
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

    async def _pending_file_marks(
        self, media: MediaFile, state: ExternalSubtitleState, library: Library
    ) -> FileMarksPayload | None:
        """(fork, Q556) 上次该改的文件标记没改成 (任务失败、取消、扫描或任务被强杀): 按库里现在的值补排."""
        config = self._file_marks
        if config is None or not config.auto_update or media.id is None:
            return None
        if subtitle_detection_disabled(state.judgement):
            return None
        if await auto_marks_ineligible_reason(self._repo, media, library) is not None:
            return None
        if await self._repo.active_exclusive_ids((TaskType.FILE_MARKS,), "media_file_id", [media.id]):
            return None
        current = media.has_subtitle
        files = chinese_subtitle_files(media.subtitle_judgement)
        logger.info("auto file marks queued again", media_file_id=media.id, path=media.path, current=current)
        return FileMarksPayload(
            media_file_id=media.id,
            previous=not current,
            current=current,
            subtitle_files=files,
            reason="上次的文件标记没更新成, 补做",
        )

    async def _sync_media_file(
        self,
        media: MediaFile,
        hit: LibraryHit,
        duration_changed: set[int],
        library: Library | None,
        marks: _ScanMarks,
    ) -> int:
        updates: MediaFileUpdates = path_number_fill(media, hit.path)  # (fork)
        mark: FileMarksPayload | None = None
        # 字幕随遍历已建好索引 (hit.subtitles); 没有 (None) 时 judge_external_subtitle 自行列同目录.
        # 字幕文件与规则都没变时沿用库里的判定记录, 不重读.
        state = None
        if library is not None:
            with contextlib.suppress(OSError):  # (fork) 字幕目录读不出: 这次不动中字结论
                state = await judge_external_subtitle(
                    hit.path, library.subtitle_extensions, previous=media.subtitle_judgement, files=hit.subtitles
                )
        if library is not None and state is not None:
            changes = state.changes_for(media)
            mark, defer = await self._auto_file_marks(media, state, library) if changes else (None, False)
            if defer:
                marks.deferred += 1
            else:
                updates.update(changes)
                if mark is not None:  # (fork, Q556) 和新值一起落库: 任务没做成时下次扫描看得出要补
                    updates["file_marks_pending"] = True
                elif media.file_marks_pending and (mark := await self._pending_file_marks(media, state, library)):
                    marks.payloads.append(mark)
                    mark = None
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
