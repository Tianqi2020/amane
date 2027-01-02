"""「加入下载」的业务: 加入 / 取消 / 交给论坛搜索 / 重新搜索 / 对账.

状态机 (请求只存 active / canceled / done, 见 ``db/download_models``):

- 加入 (``add``): 只把这部片放进下载列表 (``search_mode=listed``) 并排一次 JavLibrary「我想要」写入, **不触发搜索** (用户 12-18: 在链接清单的下载列表里选马上开始还是加入定时任务).
  片库里已有这部片的视频 -> 拒绝 (``in_library``); 弃置了且 115 上有存档 -> 算已拥有, 拒绝 (``archived``, 用「撤销弃置」取回); 其余弃置过 (``Metadata.discarded_at``) -> ``redownload`` (角标「重下」).
- 马上开始 / 加入定时任务 (``schedule``): 在论坛追踪里建 / 接管这个番号 (来源 ``download``, 之前的来源记在 ``prev_origin``), 立即到期; 马上开始再由接口入队一个只搜这些番号的论坛任务.
- 重新搜索 (``research``): 放回「只在列表里」, 追踪项还原 / 删除; 失败的 JL 写入也重置.
- 取消 (``cancel``) / 入库 (``reconcile``): 追踪项还原 (之前是想要 / 手动的改回去, 否则删, 链接留在清单), JL 想要按状态撤 (见 ``release_jl``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..db.repos import TrackingRow
from ..db.repos.downloads import (
    INTENT_ADD_RESUME,
    JL_ADDED,
    JL_FAILED,
    JL_NONE,
    JL_NOT_ON_SITE,
    JL_PENDING_ADD,
    JL_PENDING_REMOVE,
    JL_PREEXISTING,
    JL_REMOVED,
    JL_WRITING,
    STATUS_ACTIVE,
    STATUS_CANCELED,
    STATUS_DONE,
    DownloadRow,
)
from ..forum.codes import number_key
from ..forum.plan import (
    ORIGIN_DOWNLOAD,
    RESULT_BELOW_TARGET,
    RESULT_FOUND,
    RESULT_IN_LIBRARY,
    initial_schedule,
    next_after_search,
)
from ..forum.target import library_meets_target, links_meet_target
from .prescrape import queue_prescrape

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from ..config import ForumConfig
    from ..db.repos import LibraryInfo
    from ..db.repository import Repository

logger = structlog.get_logger()

KIND_DOWNLOAD = "download"
KIND_REDOWNLOAD = "redownload"

MODE_LISTED = "listed"
MODE_SCHEDULED = "scheduled"

#: 加入的结果类别.
ADDED = "added"
ALREADY = "already"
IN_LIBRARY = "in_library"
ARCHIVED = "archived"
ON_CLOUD = "on_cloud"
EMPTY = "empty"


@dataclass(frozen=True, slots=True)
class ActionResult:
    number: str
    result: str


def jl_state_on_add(previous: str) -> str:
    """加入 (含取消后重新加入) 时 JavLibrary 写入状态怎么走.

    - 上次写成功还没撤 (``pending_remove``): 站上仍是我们写的想要, 直接回 ``added``, 不必先撤再写;
    - 写入中 (``writing``): 保持, 写完由写入端按请求状态落到 ``added``;
    - 本来就想要 (``preexisting``) 保持; 其余 (没写过 / 撤掉了 / 失败 / 站上没有) 重新排写入.
    """
    if previous == JL_PENDING_REMOVE:
        return JL_ADDED
    if previous in {JL_WRITING, JL_PREEXISTING, JL_PENDING_ADD, JL_ADDED}:
        return previous
    return JL_PENDING_ADD


def jl_state_on_release(previous: str, *, library: bool, resumed: bool = False) -> str:
    """取消 (``library`` 假) 或入库 (``library`` 真) 时 JavLibrary 写入状态怎么走.

    - 我们写的想要 (``added``) -> 撤 (``pending_remove``); 写入中 (``writing``) 保持, 写入端写完发现请求已结束会转 ``pending_remove``;
    - 本来就想要 (``preexisting``): 取消时不动 (只撤我们加的); **入库后撤**, 不论是不是用户原本标的 (用户 12-18: 撤掉想要, 就变成拥有);
    - 还没写 (``pending_add``) 直接作废; 但中断后恢复出来的待加 (``resumed``, 写请求可能已发出, 页面上的想要算我们写的) 要撤; 其余回 ``none``.
    """
    if previous == JL_PENDING_ADD and resumed:
        return JL_PENDING_REMOVE
    if previous in {JL_ADDED, JL_PENDING_REMOVE}:
        return JL_PENDING_REMOVE
    if previous == JL_WRITING:
        return JL_WRITING
    if previous == JL_PREEXISTING:
        return JL_PENDING_REMOVE if library else JL_PREEXISTING
    if previous == JL_REMOVED:
        return JL_REMOVED
    return JL_NONE


class DownloadService:
    def __init__(
        self,
        repo: Repository,
        forum_cfg: Callable[[], ForumConfig],
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._cfg = forum_cfg
        self._now = now

    # --- 加入 ---

    async def add(
        self, numbers: Iterable[str], source: str = "series", *, jl_override: str | None = None
    ) -> list[ActionResult]:
        """``jl_override``: 本来要排「写想要」(``pending_add``) 时改记成这个状态 (账号上本来就想要, 或这次不写账号)."""
        keys = list(dict.fromkeys(number_key(n) for n in numbers if n.strip()))
        if not keys:
            return []
        now = self._now()
        library = await self._repo.download_library_info(keys)
        existing = await self._repo.download_get_many(keys)
        out: list[ActionResult] = []
        for key in keys:
            info = library.get(key)
            old = existing.get(key)
            if info is not None and info.has_video:
                out.append(ActionResult(key, IN_LIBRARY))
                continue
            if info is not None and info.archived and (old is None or old.status != STATUS_ACTIVE):
                out.append(ActionResult(key, ARCHIVED))
                continue
            if info is not None and info.cloud_only and (old is None or old.status != STATUS_ACTIVE):
                out.append(ActionResult(key, ON_CLOUD))
                continue
            # 读到行之后 WANT 可能改了状态: 条件写入, 没写上就重读再算, 不按旧值整行覆盖
            while old is None or old.status != STATUS_ACTIVE:
                row = self._added_row(key, info, old, source, jl_override, now)
                if await self._repo.download_replace(row, now, old):
                    logger.info("download added", number=key, kind=row.kind, source=source, jl_state=row.jl_state)
                    out.append(ActionResult(key, ADDED))
                    break
                old = await self._repo.download_get(key)
            else:
                out.append(ActionResult(key, ALREADY))
        # 想要的片预先刮削 (只有资料, 不写 NFO)
        await queue_prescrape(self._repo, [r.number for r in out if r.result == ADDED])
        return out

    def _added_row(
        self,
        key: str,
        info: LibraryInfo | None,
        old: DownloadRow | None,
        source: str,
        jl_override: str | None,
        now: datetime,
    ) -> DownloadRow:
        new_state = jl_state_on_add(old.jl_state if old is not None else JL_NONE)
        if jl_override is not None and new_state == JL_PENDING_ADD:
            new_state = jl_override
        return DownloadRow(
            number=key,
            kind=KIND_REDOWNLOAD if info is not None and info.discarded else KIND_DOWNLOAD,
            status=STATUS_ACTIVE,
            search_mode=MODE_LISTED,
            metadata_id=info.metadata_id if info is not None else None,
            source=source,
            jl_state=new_state,
            jl_intent=old.jl_intent if old is not None and new_state in {JL_WRITING, JL_PENDING_ADD} else None,
            jl_video_code=old.jl_video_code if old is not None else None,
            created_at=now,
        )

    # --- 取消 ---

    async def cancel(self, numbers: Iterable[str]) -> list[ActionResult]:
        now = self._now()
        out: list[ActionResult] = []
        for key in dict.fromkeys(number_key(n) for n in numbers if n.strip()):
            row = await self._repo.download_get(key)
            if row is None or row.status != STATUS_ACTIVE:
                out.append(ActionResult(key, "not_active"))
                continue
            await self._finish(row, STATUS_CANCELED, now, library=False)
            logger.info("download canceled", number=key)
            out.append(ActionResult(key, STATUS_CANCELED))
        return out

    async def _finish(self, row: DownloadRow, status: str, now: datetime, *, library: bool) -> None:
        """结束一个请求 (取消 / 入库): 请求置终态, 追踪项还原, JL 想要按状态撤."""
        await self._release_tracking(row)
        current: DownloadRow | None = row
        # 读到行之后 WANT 可能改了状态: 条件更新, 没改上就重读再算
        while current is not None and current.status == row.status:
            released = jl_state_on_release(
                current.jl_state, library=library, resumed=current.jl_intent == INTENT_ADD_RESUME
            )
            changes: dict[str, Any] = {
                "status": status,
                "jl_state": released,
                "jl_intent": current.jl_intent if released == JL_WRITING else None,
                "jl_next_at": None,
                "prev_origin": None,
                "search_mode": MODE_LISTED,
            }
            if status == STATUS_CANCELED:
                changes["canceled_at"] = now
            else:
                changes["done_at"] = now
            if await self._repo.download_update(
                row.number, now, expect_jl={current.jl_state}, expect_status={row.status}, **changes
            ):
                return
            current = await self._repo.download_get(row.number)

    async def _release_tracking(self, row: DownloadRow) -> None:
        """把论坛追踪项还原: 来源还是 download 的, 之前有来源就改回去 (想要 / 手动), 没有就删 (已抽出的链接留在清单)."""
        tracking = await self._repo.forum_tracking_get(row.number)
        if tracking is None or tracking.origin != ORIGIN_DOWNLOAD:
            return
        if row.prev_origin:
            await self._repo.forum_tracking_update(row.number, origin=row.prev_origin)
        else:
            await self._repo.forum_tracking_delete([row.number])

    # --- 交给论坛 ---

    async def schedule(self, numbers: Iterable[str]) -> list[ActionResult]:
        """把下载列表里的番号交给论坛追踪 (立即到期): 马上开始 / 加入定时任务共用, 区别只在接口是否另外入队一个任务."""
        now = self._now()
        out: list[ActionResult] = []
        for key in dict.fromkeys(number_key(n) for n in numbers if n.strip()):
            row = await self._repo.download_get(key)
            if row is None or row.status != STATUS_ACTIVE:
                out.append(ActionResult(key, "not_active"))
                continue
            tracking = await self._repo.forum_tracking_get(key)
            prev = row.prev_origin
            if tracking is None:
                schedule = initial_schedule(ORIGIN_DOWNLOAD, None, now)
                await self._repo.forum_tracking_save(
                    [
                        TrackingRow(
                            key,
                            ORIGIN_DOWNLOAD,
                            None,
                            now,
                            schedule.next_search_at,
                            stop_after=schedule.stop_after,
                        )
                    ]
                )
            else:
                if tracking.origin != ORIGIN_DOWNLOAD:
                    prev = tracking.origin
                schedule = initial_schedule(ORIGIN_DOWNLOAD, None, now)
                await self._repo.forum_tracking_update(
                    key,
                    origin=ORIGIN_DOWNLOAD,
                    found=False,
                    next_search_at=schedule.next_search_at,
                    stop_after=schedule.stop_after,
                    last_result=None,
                )
            await self._repo.download_update(key, now, search_mode=MODE_SCHEDULED, prev_origin=prev)
            logger.info("download scheduled", number=key, prev_origin=prev)
            out.append(ActionResult(key, MODE_SCHEDULED))
        return out

    async def research(self, numbers: Iterable[str]) -> list[ActionResult]:
        """「重新搜索」: 放回只在列表里的待搜状态 (追踪项还原 / 删除), 由列表里的马上开始或定时任务再搜; 失败的 JL 写入也重置 (次数清零)."""
        now = self._now()
        out: list[ActionResult] = []
        for key in dict.fromkeys(number_key(n) for n in numbers if n.strip()):
            row = await self._repo.download_get(key)
            if row is None or row.status != STATUS_ACTIVE:
                out.append(ActionResult(key, "not_active"))
                continue
            await self._release_tracking(row)
            changes: dict[str, Any] = {"search_mode": MODE_LISTED, "prev_origin": None}
            if row.jl_state in {JL_FAILED, JL_NOT_ON_SITE}:
                changes.update(jl_state=JL_PENDING_ADD, jl_intent=None, jl_attempts=0, jl_error=None, jl_next_at=None)
            await self._repo.download_update(key, now, **changes)
            logger.info(
                "download research requested",
                number=key,
                previous_search_mode=row.search_mode,
                previous_jl_state=row.jl_state,
                previous_jl_attempts=row.jl_attempts,
                previous_jl_error=row.jl_error,
                jl_reset="jl_state" in changes,
            )
            out.append(ActionResult(key, MODE_LISTED))
        return out

    # --- 对账 ---

    async def reconcile(self) -> ReconcileReport:
        """片库里出现了视频的进行中请求 -> 完成; 再按停止条件对账论坛追踪 (片库已达标 / 链接已达标就停, 之前误停的重开)."""
        now = self._now()
        report = ReconcileReport()
        active = await self._repo.download_list([STATUS_ACTIVE])
        library = await self._repo.download_library_info(r.number for r in active)
        for row in active:
            info = library.get(row.number)
            if info is not None and info.has_video:
                await self._finish(row, STATUS_DONE, now, library=True)
                report.done += 1
                logger.info("download done", number=row.number, kind=row.kind)
        await self._reconcile_tracking(now, report)
        return report

    async def _reconcile_tracking(self, now: datetime, report: ReconcileReport) -> None:
        cfg = self._cfg()
        tracking = await self._repo.forum_tracking_all()
        if not tracking:
            return
        library = await self._repo.download_library_info(tracking)
        facts = await self._repo.forum_link_facts(tracking)
        for number, row in tracking.items():
            if not row.found and row.next_search_at is not None:
                if library_meets_target(library.get(number), cfg):
                    await self._repo.forum_tracking_update(
                        number, found=True, next_search_at=None, last_result=RESULT_IN_LIBRARY
                    )
                    report.stopped_by_library += 1
                elif links_meet_target(facts.get(number, []), cfg):
                    await self._repo.forum_tracking_update(
                        number, found=True, next_search_at=None, last_result=RESULT_FOUND
                    )
                    report.stopped_by_links += 1
            elif (
                row.found
                and row.last_result == RESULT_FOUND
                and row.stop_after is not None
                and row.stop_after > now
                and not links_meet_target(facts.get(number, []), cfg)
                and not library_meets_target(library.get(number), cfg)
            ):
                # 设置里的目标改高了 / 以前「找到任何链接就停」留下的存量: 窗口没到期的重开, 每周继续搜
                await self._repo.forum_tracking_update(
                    number,
                    found=False,
                    last_result=RESULT_BELOW_TARGET,
                    next_search_at=next_after_search(now, row.stop_after, found=False, quota_skipped=False),
                )
                report.reopened += 1


@dataclass(slots=True)
class ReconcileReport:
    done: int = 0
    stopped_by_library: int = 0
    stopped_by_links: int = 0
    reopened: int = 0


__all__ = [
    "ADDED",
    "ALREADY",
    "EMPTY",
    "IN_LIBRARY",
    "KIND_DOWNLOAD",
    "KIND_REDOWNLOAD",
    "MODE_LISTED",
    "MODE_SCHEDULED",
    "ActionResult",
    "DownloadService",
    "ReconcileReport",
    "jl_state_on_add",
    "jl_state_on_release",
]
