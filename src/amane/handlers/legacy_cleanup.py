"""LEGACY_CLEANUP: 清除整理后留在源目录里的旧文件 (默认关闭, 只在用户本人打开设置后才会执行).

两条入口共用同一套判定与执行 (``organize/legacy_cleanup.py``):

- 手动: 媒体库页面先产出预览 (``build_preview``, 只读, 存在进程内存里, 带有效期), 用户确认后排 LEGACY_CLEANUP 任务,
  任务只能作用于预览列出的文件的子集;
- 自动: 「整理成功后自动清除」打开时, 整理任务里某部片完全落盘并提交后调用 ``clean_after_organize``.

哪些片可以清除: 整理记录 (``OrganizeHistory``) 查得到源目录; 视频在库里的当前路径上确实存在; 按去向库模板算出的新 NFO
存在; 源视频确实已不在源路径. 清除只把文件挪进源库的回收目录 (可还原), 同库与整理共用一把锁.
"""

from __future__ import annotations

import asyncio
import csv
import os
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import (
    failures,  # (fork)
    task_issues,  # (fork)
)
from ..db.models import TaskErrorKind
from ..library import TRASH_DIRNAME, TrashBatch, TrashBatchKind
from ..library.rules import WORK_LOG_FILENAME
from ..organize import resolve_companion_paths
from ..organize.legacy_assets import title_key
from ..organize.legacy_cleanup import (
    FilmInputs,
    FilmPlan,
    LegacyFile,
    LegacySkipReason,
    SkippedItem,
    execute_film,
    plan_film,
)
from ..utils.path import is_descendant, path_key
from ..utils.settle import finish_despite_cancel, settle_before_cancel
from ..utils.threads import in_thread, path_is_dir
from ._common import (
    LibraryTaskLocks,
    stalled_postpone,  # (fork, Q425)
)
from .models import LEGACY_CLEANUP_SKIP_LIMIT, LegacyCleanupPayload, LegacyCleanupResult, LegacyCleanupSkip
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import Library, MediaFile, Metadata, OrganizeHistory
    from ..db.repository import Repository
    from .hot_source import HotSource

__all__ = [
    "DISABLED_MESSAGE",
    "LEGACY_FILES_DIRNAME",
    "LegacyCleanupHandler",
    "LegacyCleanupPreview",
    "LegacyCleanupStore",
    "RunSummary",
    "backfill_history_from_worklog",
    "build_preview",
    "clean_after_organize",
    "known_titles_by_dir",
    "plan_history_rows",
    "retain_dir_for",
    "run_plans",
]

logger = structlog.get_logger()

LEGACY_FILES_DIRNAME = "legacy_files"
"""数据目录下旧文件的留底目录 (旧 NFO 与索引); 见 ``retain_nfo``."""

PREVIEW_TTL_SECONDS = 3600
PREVIEW_KEEP = 4

DISABLED_MESSAGE = "「清除旧文件」没有打开: 请先到「设置 › 弃置与回收站」打开「允许清除旧文件」"


def retain_dir_for(data_dir: Path | None) -> Path | None:
    return data_dir / LEGACY_FILES_DIRNAME if data_dir is not None else None


# --- 预览与存放 ---


@dataclass
class LegacyCleanupPreview:
    """一份清除预览: 只在进程内存里, 不落库; 过期或进程重启即丢失, 要重新生成."""

    preview_id: str
    library_id: int
    library_root: Path
    created_at: datetime
    plans: list[FilmPlan] = field(default_factory=list)
    """有旧文件可清除的影片."""
    reported: list[FilmPlan] = field(default_factory=list)
    """不清除、但要报告的影片: 整部片没通过前提, 或只剩被跳过的文件."""
    clean_history_ids: list[int] = field(default_factory=list)
    """核对过、源目录里已经没有旧文件的整理记录: 执行时顺手记为已清除."""
    executed: bool = False

    @property
    def total_files(self) -> int:
        return sum(len(plan.files) for plan in self.plans)

    @property
    def total_size(self) -> int:
        return sum(plan.total_size for plan in self.plans)


@dataclass
class LegacyCleanupStore:
    """进程内的预览存放: 每库保留最近几份, 过期即视为不存在; 已执行的预览是花掉的, 不能再执行."""

    keep: int = PREVIEW_KEEP
    ttl_seconds: int = PREVIEW_TTL_SECONDS
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    _previews: dict[int, list[LegacyCleanupPreview]] = field(default_factory=dict)

    def put(self, preview: LegacyCleanupPreview) -> None:
        bucket = self._previews.setdefault(preview.library_id, [])
        bucket.append(preview)
        if len(bucket) > self.keep:
            del bucket[: len(bucket) - self.keep]

    def get(self, preview_id: str) -> LegacyCleanupPreview | None:
        for bucket in self._previews.values():
            for preview in bucket:
                if preview.preview_id == preview_id:
                    return None if self._expired(preview) else preview
        return None

    def drop_library(self, library_id: int) -> None:
        self._previews.pop(library_id, None)

    def _expired(self, preview: LegacyCleanupPreview) -> bool:
        return self.now() - preview.created_at > timedelta(seconds=self.ttl_seconds)


# --- 判定 (数据库 + 磁盘) ---


@dataclass
class _Lookup:
    """一次判定里重复用到的库 / 元数据查询缓存."""

    repo: Repository
    libraries: dict[int, Library | None] = field(default_factory=dict)
    metadata: dict[int, Metadata | None] = field(default_factory=dict)

    async def library(self, library_id: int) -> Library | None:
        if library_id not in self.libraries:
            self.libraries[library_id] = await self.repo.get_library(library_id)
        return self.libraries[library_id]

    async def meta(self, metadata_id: int) -> Metadata | None:
        if metadata_id not in self.metadata:
            self.metadata[metadata_id] = await self.repo.get_metadata(metadata_id)
        return self.metadata[metadata_id]


def _skipped_plan(inputs: FilmInputs, reason: LegacySkipReason, detail: str = "") -> FilmPlan:
    return FilmPlan(inputs, film_skip=reason, film_skip_detail=detail)


async def _neighbour_products(
    lookup: _Lookup, directory: Path, library_ids: Sequence[int]
) -> tuple[frozenset[str], frozenset[str]] | None:
    """``directory`` 里每个影片按其所在库的模板算出的成品路径: (文件, 剧照目录).

    原地整理时源目录就是去向目录, 这些成品绝不能被当成旧文件. 有影片的模板渲染不出时返回 ``None``: 它的成品路径
    未知, 无法排除, 这部片整个不清除.
    """
    files: set[str] = set()
    dirs: set[str] = set()
    here = path_key(directory)
    seen: set[int] = set()
    for library_id in dict.fromkeys(library_ids):
        for media in await lookup.repo.list_media_files_under(library_id, str(directory)):
            if media.id is None or media.id in seen or path_key(Path(media.path).parent) != here:
                continue
            seen.add(media.id)
            if media.metadata_id is None:
                continue
            metadata = await lookup.meta(media.metadata_id)
            library = await lookup.library(media.library_id)
            if metadata is None or library is None:
                continue
            try:
                # 与整理写出同一份性别表: {actress} 渲染不同, 成品位置就对不上, 会被当成旧文件清掉.
                genders = await lookup.repo.get_film_actor_genders(metadata)
                paths = resolve_companion_paths(
                    library, metadata, Path(media.path), safe_dirs=None, actor_genders=genders
                )
            except ValueError as exc:
                logger.warning("legacy cleanup: companion paths not resolvable", path=media.path, error=str(exc))
                return None
            files.update(path_key(p) for p in (paths.nfo, paths.thumb, paths.poster, paths.fanart, paths.trailer))
            dirs.add(path_key(paths.extrafanart_dir))
    return frozenset(files), frozenset(dirs)


@in_thread
def _disk_checks(inputs: FilmInputs, nfo: Path | None) -> tuple[LegacySkipReason, str] | None:
    """成品核对与源视频核对 (磁盘): 不通过时返回原因."""
    if not inputs.dest_video.is_file():
        return LegacySkipReason.VIDEO_MISSING, str(inputs.dest_video)
    if nfo is not None and not nfo.is_file():
        return LegacySkipReason.NFO_MISSING, str(nfo)
    if os.path.lexists(inputs.source_video):
        return LegacySkipReason.SOURCE_VIDEO_PRESENT, str(inputs.source_video)
    return None


@in_thread
def _plan_film_in_thread(inputs: FilmInputs) -> FilmPlan:
    return plan_film(inputs)


async def plan_history_rows(
    repo: Repository,
    rows: Sequence[OrganizeHistory],
    *,
    source_library: Library,
    video_extensions: frozenset[str],
    known_by_dir: Mapping[str, frozenset[str]],
) -> list[FilmPlan]:
    """每条整理记录给出一个 ``FilmPlan``: 影片级前提不通过的带 ``film_skip``, 其余带旧文件清单."""
    lookup = _Lookup(repo)
    root = Path(source_library.path)
    plans: list[FilmPlan] = []
    for row in rows:
        source_video = Path(row.source_path)
        media = await repo.get_media_file(row.media_file_id)
        inputs = FilmInputs(
            history_id=row.id or 0,
            media_file_id=row.media_file_id,
            metadata_id=row.metadata_id,
            number=row.number,
            library_id=source_library.id or row.source_library_id,
            library_root=root,
            source_video=source_video,
            dest_video=Path(row.dest_path),
            organized_at=row.organized_at,
            video_extensions=video_extensions,
            subtitle_extensions=tuple(source_library.subtitle_extensions),
        )
        problem = await _media_problem(lookup, row, media)
        if problem is not None:
            plans.append(_skipped_plan(inputs, *problem))
            continue
        assert media is not None
        assert media.metadata_id is not None
        metadata = await lookup.meta(media.metadata_id)
        dest_library = await lookup.library(media.library_id)
        assert metadata is not None and dest_library is not None
        nfo: Path | None = None
        if dest_library.write_nfo:
            try:
                genders = await repo.get_film_actor_genders(metadata)
                nfo = resolve_companion_paths(
                    dest_library, metadata, Path(media.path), safe_dirs=None, actor_genders=genders
                ).nfo
            except ValueError as exc:
                plans.append(_skipped_plan(inputs, LegacySkipReason.NFO_MISSING, str(exc)))
                continue
        failure = await _disk_checks(inputs, nfo)
        if failure is not None:
            plans.append(_skipped_plan(inputs, *failure))
            continue
        directory = source_video.parent
        products = await _neighbour_products(
            lookup, directory, [source_library.id or row.source_library_id, media.library_id]
        )
        if products is None:
            plans.append(_skipped_plan(inputs, LegacySkipReason.NEIGHBOUR_UNRESOLVED, str(directory)))
            continue
        protected_files, protected_dirs = products
        known = set(known_by_dir.get(path_key(directory), frozenset()))
        known.add(title_key(source_video.stem))
        plans.append(
            await _plan_film_in_thread(
                replace(
                    inputs,
                    number=metadata.number or inputs.number,
                    metadata_id=media.metadata_id,
                    protected_files=protected_files,
                    protected_dirs=protected_dirs,
                    known_titles=frozenset(known),
                )
            )
        )
    return plans


async def _media_problem(
    lookup: _Lookup, row: OrganizeHistory, media: MediaFile | None
) -> tuple[LegacySkipReason, str] | None:
    if media is None:
        return LegacySkipReason.MEDIA_MISSING, "库里已没有这个影片行"
    if path_key(media.path) != path_key(row.dest_path):
        return LegacySkipReason.NOT_CURRENT, media.path
    if media.metadata_id is None or await lookup.meta(media.metadata_id) is None:
        return LegacySkipReason.MEDIA_MISSING, "没有元数据"
    if await lookup.library(media.library_id) is None:
        return LegacySkipReason.LIBRARY_MISSING, ""
    return None


def is_vanished_source(plan: FilmPlan) -> bool:
    """源目录已经不存在 (无读取错误): 没有旧文件可清, 不属于要报告的「不清除」."""
    return plan.film_skip is LegacySkipReason.SOURCE_DIR_MISSING and not plan.film_skip_detail


def known_titles_by_dir(rows: Sequence[OrganizeHistory]) -> dict[str, frozenset[str]]:
    """各源目录里出现过的片名 (整理记录里的视频名, 含已清除的): 先后清除的两部片不会误认领共用文件."""
    grouped: dict[str, set[str]] = {}
    for row in rows:
        source = Path(row.source_path)
        grouped.setdefault(path_key(source.parent), set()).add(title_key(source.stem))
    return {key: frozenset(value) for key, value in grouped.items()}


@in_thread
def _read_worklog(path: Path) -> list[list[str]]:
    try:
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as handle:
            return [row for row in csv.reader(handle) if row]
    except FileNotFoundError:
        return []
    except OSError as exc:  # (fork) 读不出不是「没有记录」
        task_issues.warn("读整理记录表", path.name, exc)
        return []


def _local_time(text: str) -> datetime | None:
    try:
        return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S").astimezone(UTC)
    except ValueError:
        return None


async def backfill_history_from_worklog(repo: Repository, source_library: Library) -> int:
    """功能上线前整理过的片: 从去向库根的整理记录 (CSV, 结果为「已整理」/「纠错移出」) 补一行整理记录.

    只补库里仍有该影片行、且还没有任何整理记录的片; 每一行都容错 (格式不对、路径对不上就跳过).
    返回补的行数.
    """
    assert source_library.id is not None
    added = 0
    source_root = Path(source_library.path)
    for target_id in dict.fromkeys(
        i for i in (source_library.organize_target_id, source_library.misfit_target_id) if i is not None
    ):
        target = await repo.get_library(target_id)
        if target is None:
            continue
        rows = await _read_worklog(Path(target.path) / WORK_LOG_FILENAME)
        latest: dict[str, tuple[list[str], datetime]] = {}
        for row in rows[1:]:
            if len(row) < 6 or row[1] != source_library.name or row[4] not in ("已整理", "纠错移出"):
                continue
            organized_at = _local_time(row[0])
            # 坏行 (时间解析不了、路径缺失、不在源库内) 一律不收, 也就不会盖掉同一去向路径上的好行.
            if organized_at is None or not row[3] or not row[5] or not is_descendant(row[3], source_root):
                continue
            latest[path_key(row[5])] = (row, organized_at)
        for row, organized_at in latest.values():
            try:
                media = await repo.get_media_file_by_path(row[5])
                if media is None or media.id is None or await repo.list_organize_history(media_file_id=media.id):
                    continue
                if media.number and row[2] and media.number.casefold() != row[2].casefold():
                    logger.warning("legacy cleanup: worklog number differs", row=row, number=media.number)
                    continue
                await repo.add_organize_history(
                    media_file_id=media.id,
                    metadata_id=media.metadata_id,
                    number=media.number or row[2] or None,
                    source_library_id=source_library.id,
                    source_path=row[3],
                    dest_path=media.path,
                    dest_library_id=media.library_id,
                    organized_at=organized_at,
                    backfilled=True,
                )
                added += 1
            except Exception as exc:
                task_issues.warn("回填整理记录", row[3], exc)
                logger.warning("legacy cleanup: worklog row skipped", row=row, error=str(exc))
    return added


async def build_preview(
    repo: Repository, library: Library, hot: HotSettings, *, store: LegacyCleanupStore | None = None
) -> LegacyCleanupPreview:
    """产出一份预览 (只读磁盘; 只为功能上线前整理过的片补整理记录这一处写库). 影片按番号排序."""
    assert library.id is not None
    await backfill_history_from_worklog(repo, library)
    rows = await repo.list_organize_history_by_source_library(library.id)
    latest = {row.media_file_id: row for row in rows}
    pending = list(latest.values())  # 已清除过的也重新判定: 还原或撤回后文件又回来了, 仍可清除
    was_cleaned = {row.id or 0 for row in pending if row.cleaned_at is not None}
    plans = await plan_history_rows(
        repo,
        pending,
        source_library=library,
        video_extensions=frozenset(hot.watcher.media_extensions),
        known_by_dir=known_titles_by_dir(rows),
    )
    preview = LegacyCleanupPreview(
        preview_id=secrets.token_urlsafe(16),
        library_id=library.id,
        library_root=Path(library.path),
        created_at=datetime.now(UTC),
    )
    for plan in plans:
        if plan.files:
            preview.plans.append(plan)
        elif is_vanished_source(plan):
            preview.clean_history_ids.append(plan.inputs.history_id)  # 源目录已不在: 没有旧文件, 算清干净
        elif plan.inputs.history_id in was_cleaned and not plan.skips:
            continue  # 早先清除过, 现在只是影片后来变动 (被删、再挪走等): 不再每次报告
        elif plan.film_skip is not None or plan.skips:
            preview.reported.append(plan)
        else:
            preview.clean_history_ids.append(plan.inputs.history_id)
    preview.plans.sort(key=lambda plan: (plan.inputs.number or "", plan.inputs.media_file_id))
    preview.reported.sort(key=lambda plan: (plan.inputs.number or "", plan.inputs.media_file_id))
    if store is not None:
        store.put(preview)
    return preview


# --- 执行 ---


@dataclass
class RunSummary:
    films: int = 0
    moved: int = 0
    moved_bytes: int = 0
    dirs_removed: int = 0
    skips: list[tuple[str | None, SkippedItem]] = field(default_factory=list)
    failed: int = 0
    batches: list[str] = field(default_factory=list)

    @property
    def skipped(self) -> int:
        return len(self.skips)

    def note(self) -> str:
        """工作记录「说明」列用的一句话."""
        if not (self.moved or self.skips or self.failed):
            return ""
        text = f"已清除旧文件 {self.moved} 个 (进回收目录)" if self.moved else "没有清除旧文件"
        if self.dirs_removed:
            text += f", 删空目录 {self.dirs_removed} 个"
        if self.skips or self.failed:
            reasons = sorted(
                {item.reason.value for _n, item in self.skips} | ({"move_failed"} if self.failed else set())
            )
            text += f"; 未清除 {len(self.skips) + self.failed} 个 ({', '.join(reasons)})"
        return text


class _FilmFailed(Exception):
    """(fork, Q610) 最后一部没做成: 让 ``finish_despite_cancel`` 照记取消, 不按完成记."""


async def run_plans(
    repo: Repository,
    plans: Sequence[FilmPlan],
    *,
    batch: TrashBatch,
    retain_dir: Path | None,
    remove_empty_dirs: bool,
    progress: Callable[[int, int, str], Awaitable[None]] | None = None,
    summary: RunSummary | None = None,
    finish: Callable[[RunSummary], Awaitable[None]] | None = None,
) -> RunSummary:
    """逐部执行; 一部片的失败不影响其它. 旧文件全部挪走的影片记为已清除.

    (fork, Q610) 一部片的挪文件和记清除是一个整体: 开始了就做完再抛取消, 做成的部分记在 ``summary`` 里.
    给了 ``finish`` (挪完后的收尾) 时, 最后一部连同收尾期间来的取消作罢, 任务按完成记; 没做成则照记取消.
    """
    summary = RunSummary() if summary is None else summary
    total = len(plans)

    async def clean_film(plan: FilmPlan) -> bool:
        """返回这一部是否做成 (没有挪不动的文件, 该记的清除记录记上了)."""
        inputs = plan.inputs
        try:
            outcome = await asyncio.to_thread(
                execute_film,
                plan,
                plan.files,
                batch=batch,
                retain_dir=retain_dir,
                remove_empty_dirs=remove_empty_dirs,
            )
        except Exception as exc:  # 单部片出错 (权限、网络盘断开等): 记下继续下一部
            logger.error("legacy cleanup: film failed", number=inputs.number, error=str(exc), exc_info=exc)
            summary.failed += 1
            summary.skips.append((inputs.number, SkippedItem(LegacySkipReason.MOVE_FAILED, None, str(exc))))
            return False
        if outcome.moved:
            summary.films += 1
        summary.moved += len(outcome.moved)
        summary.moved_bytes += outcome.moved_size
        summary.dirs_removed += outcome.dirs_removed
        summary.failed += len(outcome.failed)
        summary.skips.extend((inputs.number, item) for item in (*outcome.skipped, *outcome.failed))
        if outcome.batch and outcome.batch not in summary.batches:
            summary.batches.append(outcome.batch)
        if len(outcome.moved) == len(plan.files) and not outcome.skipped and not outcome.failed and not plan.incomplete:
            try:
                with failures.watch("cleanup_mark", "旧文件已挪走但没能标记为已清理"):
                    await repo.mark_organize_history_cleaned([inputs.history_id], batch=outcome.batch)
            except Exception as exc:
                logger.warning("legacy cleanup: marking history failed", history_id=inputs.history_id, error=str(exc))
                return False
        return not outcome.failed

    async def report(index: int, plan: FilmPlan) -> None:
        if progress is not None:
            await progress(index, total, plan.inputs.number or "")

    async def last_step(plan: FilmPlan, finish: Callable[[RunSummary], Awaitable[None]]) -> None:
        ok = await clean_film(plan)
        await report(total, plan)
        await finish(summary)
        if not ok:
            raise _FilmFailed

    for index, plan in enumerate(plans, start=1):
        if finish is not None and index == total:
            late = partial(task_issues.warn_late_cancel, plan.inputs.number or "")
            with suppress(_FilmFailed):  # 没有取消: 失败已记在 summary 里
                await finish_despite_cancel(last_step(plan, finish), on_dropped=late)
            return summary
        await settle_before_cancel(clean_film(plan))
        await report(index, plan)
    if finish is not None:  # 一部都不用挪
        await finish(summary)
    return summary


def _run_result(library_id: int, summary: RunSummary, excluded: int) -> LegacyCleanupResult:
    return LegacyCleanupResult(
        library_id=library_id,
        films=summary.films,
        moved=summary.moved,
        moved_bytes=summary.moved_bytes,
        dirs_removed=summary.dirs_removed,
        skipped=summary.skipped,
        failed=summary.failed,
        excluded=excluded,
        batches=summary.batches,
        skips=[
            LegacyCleanupSkip(
                reason=item.reason,
                number=number,
                path=str(item.path) if item.path is not None else None,
                detail=item.detail,
            )
            for number, item in summary.skips[:LEGACY_CLEANUP_SKIP_LIMIT]
        ],
    )


class LegacyCleanupHandler(TaskHandler[LegacyCleanupPayload, LegacyCleanupResult]):
    """执行一份清除预览: 不重新判定, 只对预览列出的文件做复验后挪走.

    「清除旧文件」设置关闭时直接失败. 同库执行期与 ORGANIZE / DELETE 共用一把锁.
    """

    def __init__(
        self,
        repo: Repository,
        store: LegacyCleanupStore,
        config: HotSettings,
        *,
        data_dir: Path | None = None,
        library_locks: LibraryTaskLocks | None = None,
        hot_source: HotSource | None = None,
    ):
        super().__init__(payload_t=LegacyCleanupPayload, result_t=LegacyCleanupResult)
        self._repo = repo
        self._store = store
        self._config = config
        self._data_dir = data_dir
        self._library_locks = library_locks if library_locks is not None else LibraryTaskLocks()
        self._hot_source = hot_source
        # (fork, Q610) 按预览编号记做到哪了, 取消或崩溃时 ``failure_result`` 取走
        self._reports: dict[str, tuple[RunSummary, int]] = {}

    def failure_result(self, payload: LegacyCleanupPayload) -> LegacyCleanupResult | None:
        """取消或崩溃时留下已清的部分."""
        report = self._reports.pop(payload.preview_id, None)
        return None if report is None else _run_result(payload.library_id, *report)

    def _hot(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._config

    async def _replan(
        self, library: Library, chosen: Sequence[FilmPlan], hot: HotSettings
    ) -> tuple[list[FilmPlan], list[tuple[str | None, SkippedItem]]]:
        """持锁后对选中的影片重新判定 (预览之后数据库与磁盘都可能变), 与预览列出的文件取交集.

        重新判定不通过的影片整部跳过并报告; 文件不在预览里、或大小 / 修改时间与预览不同的一律不动.
        """
        skips: list[tuple[str | None, SkippedItem]] = []
        if not chosen:
            return [], skips
        assert library.id is not None
        rows = await self._repo.list_organize_history_by_ids([plan.inputs.history_id for plan in chosen])
        all_rows = await self._repo.list_organize_history_by_source_library(library.id)
        fresh_plans = await plan_history_rows(
            self._repo,
            rows,
            source_library=library,
            video_extensions=frozenset(hot.watcher.media_extensions),
            known_by_dir=known_titles_by_dir(all_rows),
        )
        fresh = {plan.inputs.history_id: plan for plan in fresh_plans}
        plans: list[FilmPlan] = []
        for old in chosen:
            new = fresh.get(old.inputs.history_id)
            if new is None or new.film_skip is not None:
                reason = (
                    new.film_skip if new is not None and new.film_skip is not None else LegacySkipReason.MEDIA_MISSING
                )
                detail = new.film_skip_detail if new is not None else ""
                skips.append((old.inputs.number, SkippedItem(reason, None, detail)))
                continue
            seen = {path_key(item.path): item for item in new.files}
            keep: list[LegacyFile] = []
            for item in old.files:
                current = seen.get(path_key(item.path))
                if current is not None and (current.size, current.mtime_ns) == (item.size, item.mtime_ns):
                    keep.append(item)
                else:
                    skips.append(
                        (old.inputs.number, SkippedItem(LegacySkipReason.CHANGED, item.path, "重新判定时与预览不一致"))
                    )
            plans.append(replace(new, files=keep, incomplete=len(keep) != len(old.files)))
        return plans, skips

    async def handle(self, payload: LegacyCleanupPayload) -> TaskResult[LegacyCleanupResult]:
        hot = self._hot()
        if not hot.legacy_cleanup.enabled:
            return TaskResult(success=False, error=DISABLED_MESSAGE)
        preview = self._store.get(payload.preview_id)
        if preview is None:
            return TaskResult(
                success=False,
                error="预览不存在或已过期, 请重新生成预览后再确认",
                error_kind=TaskErrorKind.PREVIEW_EXPIRED,
            )
        if preview.library_id != payload.library_id:
            return TaskResult(success=False, error="预览与目标库不一致")
        library = await self._repo.get_library(payload.library_id)
        if library is None:
            return TaskResult(
                success=False, error=f"媒体库 {payload.library_id} 不存在", error_kind=TaskErrorKind.TARGET_MISSING
            )
        if path_key(library.path) != path_key(preview.library_root):
            return TaskResult(success=False, error=f"库路径已变更: {preview.library_root} → {library.path}")
        if waiting := await stalled_postpone(self._repo, [payload.library_id]):  # (fork, Q425)
            return waiting
        if not await path_is_dir(preview.library_root):
            return TaskResult(success=False, error=f"不是目录: {library.path}")
        assert library.id is not None

        lock = await self._library_locks.get(library.id)
        async with lock:
            # 复验在锁内: 同一份预览被提交两次时只有先拿到锁的那次能执行; 从这里开始动盘, 预览随即作废.
            if preview.executed:
                return TaskResult(
                    success=False,
                    error="该预览已经执行过, 请重新生成预览后再确认",
                    error_kind=TaskErrorKind.PREVIEW_EXPIRED,
                )
            preview.executed = True
            included_ids = set(payload.include)
            chosen = [plan for plan in preview.plans if plan.inputs.media_file_id in included_ids]
            excluded = len(preview.plans) - len(chosen)
            plans, replan_skips = await self._replan(library, chosen, hot)
            batch = TrashBatch.start(TrashBatchKind.LEGACY_CLEANUP)
            await self.report_progress(0, len(plans), "legacy_cleanup")
            summary = RunSummary(skips=list(replan_skips))
            self._reports[payload.preview_id] = (summary, excluded)

            async def finish(_summary: RunSummary) -> None:
                if preview.clean_history_ids:
                    await self._repo.mark_organize_history_cleaned(preview.clean_history_ids, batch=None)
                await self.report_progress(len(plans), len(plans), "done")

            await run_plans(
                self._repo,
                plans,
                batch=batch,
                retain_dir=retain_dir_for(self._data_dir),
                remove_empty_dirs=hot.legacy_cleanup.remove_empty_dirs,
                progress=self.report_progress,
                summary=summary,
                finish=finish,
            )
            self._reports.pop(payload.preview_id, None)

        logger.info(
            "legacy cleanup completed",
            library_id=library.id,
            films=summary.films,
            moved=summary.moved,
            moved_bytes=summary.moved_bytes,
            dirs_removed=summary.dirs_removed,
            skipped=summary.skipped,
            failed=summary.failed,
            excluded=excluded,
            batches=summary.batches,
            trash=str(preview.library_root / TRASH_DIRNAME),
        )
        self._reports.pop(payload.preview_id, None)
        return TaskResult(True, result=_run_result(library.id, summary, excluded))


# --- 整理成功后自动清除 ---


async def clean_after_organize(
    repo: Repository,
    *,
    media_file_id: int,
    source_library: Library,
    placed: Path,
    hot: HotSettings,
    batch: TrashBatch,
    data_dir: Path | None,
    known_titles: Mapping[str, frozenset[str]],
    video_extensions: frozenset[str],
    ran: RunSummary | None = None,
) -> RunSummary | None:
    """整理里某部片完全落盘并提交后清除它的旧文件. 设置没开 (或「整理成功后自动清除」没开) 时什么都不做返回 None.

    调用方已持有同库的锁; 出错由调用方捕获 (清除失败不让整理失败).
    """
    if not (hot.legacy_cleanup.enabled and hot.legacy_cleanup.after_organize):
        return None
    history = await repo.list_organize_history(media_file_id=media_file_id)
    row = history[-1] if history else None
    if row is None or row.cleaned_at is not None or path_key(row.dest_path) != path_key(placed):
        return None
    plans = await plan_history_rows(
        repo, [row], source_library=source_library, video_extensions=video_extensions, known_by_dir=known_titles
    )
    summary = RunSummary()
    for plan in plans:
        if is_vanished_source(plan):
            await repo.mark_organize_history_cleaned([plan.inputs.history_id], batch=None)
            plan.film_skip = None
        elif plan.film_skip is not None:
            summary.skips.append((plan.inputs.number, SkippedItem(plan.film_skip, None, plan.film_skip_detail)))
    runnable = [plan for plan in plans if plan.film_skip is None]
    if runnable:
        done = await run_plans(
            repo,
            runnable,
            batch=batch,
            retain_dir=retain_dir_for(data_dir),
            remove_empty_dirs=hot.legacy_cleanup.remove_empty_dirs,
            summary=ran,
        )
        done.skips.extend(summary.skips)
        summary = done
        if not any(plan.files or plan.skips for plan in runnable):
            await repo.mark_organize_history_cleaned([row.id or 0], batch=None)
    return summary
