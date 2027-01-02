"""兜底站请求失败的数据访问 (fork 自有; 业务见 ``amane.handlers.rescue_failures``, 台账 Q214)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import ColumnElement, exists, func, update
from sqlalchemy.orm import aliased
from sqlmodel import col, select

from ...rescue_permanent import PERMANENT_STATUS, permanent_failure_reason, revive_reasons
from ..models import Task
from ..rescue_failure_models import RescueFailure, RescueSiteHealth
from ..task_ids import since_task
from .base import RepositoryMixinBase

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from sqlmodel.ext.asyncio.session import AsyncSession

logger = structlog.get_logger(__name__)

REVIVED_SOURCE = "revived"
"""``RescueFailure.source``: 站点恢复时从固定失败复活的行."""
FAILED_STATUSES = frozenset({"failed", "timeout"})
"""``RescueSiteReport.status`` 里算「站点没答复」的取值."""
ANSWERED_STATUSES = frozenset({"accepted", "unused", "discarded", "not_found"})
"""站点对这部片给了答复 (取到数据 / 没通过核对 / 查无此片): 解决该片该站的失败记录."""
NO_REQUEST_REASONS = frozenset(
    {"cooldown", "queue_timeout", "archive_budget", "archive_failed", "browser_paused", "rate_limited"}
)
"""失败状态但其实没发请求 (存档站冷却 / 在共享门前排队超时) 或不算站点故障 (存档剧照兜底的预算用完 / 存档不可达, 见 ``handlers/archive_gap.py``): 记失败 (这部片这个站没取到), 不计入站点健康."""
NO_REQUEST_SITE_REASONS = frozenset({("javlibrary", "fetch_timeout")})
"""(站, 原因): javlibrary 经过盾服务排队, 取回超时多半是排在别的请求后面, 不是站点故障, 同样不计入站点健康."""
FILLED_SKIP_REASON = "nothing_to_fill"
"""``skipped`` 的这个原因 = 允许字段都已有值, 没必要请求: 此前的失败行不再有意义, 算已解决."""


NAMED_ASK = "named"
"""``RescueFailure.wanted`` 里的记号: 这个站是任务点名问的 (``ScrapePayload.ask_named``). 没得到答复前一直算还缺, 自动补抓照样点名."""


@dataclass(frozen=True, slots=True)
class RescueOutcome:
    """一部片里一个兜底站这次的结果 (取自任务结果的 ``rescue_report``)."""

    site: str
    status: str
    reason: str | None = None
    wanted: tuple[str, ...] = ()
    costar_only: bool = False


@dataclass(frozen=True, slots=True)
class RescueRecordResult:
    recovered_sites: tuple[str, ...] = ()
    """这次从故障状态恢复的站 (连续失败达阈值后首次有答复)."""
    faulty_sites: tuple[str, ...] = ()
    """这次新判为故障的站."""
    answered_sites: tuple[str, ...] = ()
    """(fork, Q229) 这次有答复的站 (含没发生故障转换的): 浏览器暂停期间记下的失败行靠它在站点首次有答复时补抓."""


def rescue_failed_clause() -> ColumnElement[bool]:
    """任务记过未解决的兜底站失败行 (任务列表「兜底站失败」徽标与筛选的同一判据, 见 ``rescue_failed_task_ids``)."""
    created = aliased(Task)  # (fork) 子查询不与外层相关, 只算一次 (task_id 没索引, 逐行 EXISTS 慢三个数量级)
    return col(Task.id).in_(
        select(col(RescueFailure.task_id))
        .join(created, col(created.id) == col(RescueFailure.task_id))
        .where(
            col(RescueFailure.resolved_at).is_(None),
            col(RescueFailure.last_failed_at) >= col(created.created_at),  # 更早的是同号旧任务记的
        )
    )


class RescueFailuresRepoMixin(RepositoryMixinBase):
    async def record_rescue_outcomes(
        self,
        metadata_id: int,
        task_id: int | None,
        outcomes: Sequence[RescueOutcome],
        *,
        fault_threshold: int,
        now: datetime | None = None,
    ) -> RescueRecordResult:
        """写一部片这次刮削里各兜底站的结果: 失败的记 / 刷新失败行, 有答复的解决失败行, 并按站更新连续失败数与故障 / 恢复状态."""
        stamp = now or datetime.now(UTC)
        recovered: list[str] = []
        faulty: list[str] = []
        answered: list[str] = []
        async with self._write_session() as session:
            for item in outcomes:
                failed = item.status in FAILED_STATUSES
                if item.status == "skipped" and item.reason == FILLED_SKIP_REASON:
                    # 字段已经齐了 (没请求): 此前的失败行解决掉, 不动站点健康 (没有答复也没有失败)
                    stale = (
                        await session.exec(
                            select(RescueFailure).where(
                                RescueFailure.metadata_id == metadata_id,
                                RescueFailure.site == item.site,
                                col(RescueFailure.resolved_at).is_(None),
                            )
                        )
                    ).first()
                    if stale is not None and NAMED_ASK not in stale.wanted:  # 点名问的还没答复: 不因字段齐了结案
                        stale.resolved_at, stale.resolved_by = stamp, "filled"
                        session.add(stale)
                    continue
                if not failed and item.status not in ANSWERED_STATUSES:
                    continue
                row = (
                    await session.exec(
                        select(RescueFailure).where(
                            RescueFailure.metadata_id == metadata_id, RescueFailure.site == item.site
                        )
                    )
                ).first()
                health = await session.get(RescueSiteHealth, item.site)
                permanent = permanent_failure_reason(item.site, item.status, item.reason)  # (fork) 固定失败
                # 站点恢复时复活过的固定失败行 (``source == "revived"``): 补抓后再失败直接回到固定失败, 不再计站点健康, 否则会反复进出故障
                revived_before = row is not None and row.source == REVIVED_SOURCE
                if failed:
                    stored_status = PERMANENT_STATUS if permanent is not None else item.status
                    if row is None:
                        session.add(
                            RescueFailure(
                                metadata_id=metadata_id,
                                site=item.site,
                                status=stored_status,
                                reason=item.reason,
                                wanted=list(item.wanted),
                                costar_only=item.costar_only,
                                task_id=task_id,
                                first_failed_at=stamp,
                                last_failed_at=stamp,
                            )
                        )
                    else:
                        # 点名问的行在答复之前记号一直留着 (之后的失败未必还是点名任务记的)
                        named = row.resolved_at is None and NAMED_ASK in row.wanted
                        if row.resolved_at is not None:
                            row.resolved_at, row.resolved_by = None, ""
                            row.first_failed_at, row.retries, row.last_retry_at = stamp, 0, None
                        if (
                            item.reason == "browser_paused"
                            and row.retries > 0
                            and row.last_retry_at is not None
                            and row.last_retry_at >= row.last_failed_at
                        ):
                            # (fork, Q229) 自动补抓排出之后的这次失败是浏览器暂停造成的 (没发请求): 退回那次补抓次数.
                            # 记完 ``last_failed_at`` 就晚于 ``last_retry_at``, 同一次补抓不会重复退.
                            row.retries -= 1
                        row.status, row.reason, row.task_id, row.last_failed_at = (
                            stored_status,
                            item.reason,
                            task_id,
                            stamp,
                        )
                        row.wanted, row.costar_only = list(item.wanted), item.costar_only
                        if named and NAMED_ASK not in row.wanted:
                            row.wanted, row.costar_only = [*row.wanted, NAMED_ASK], False
                        if not (revived_before and permanent is not None):
                            row.source = "scrape"
                        session.add(row)
                    if permanent is not None:
                        # (fork) 固定失败: 这部片不再自动补抓; 但照样计站点健康 (连续失败数): 同一时段多部片同时出现、达到故障阈值就转成
                        # 站点故障 (全站改了年龄验证机制时要能告警), 站点恢复后这些行转回暂时失败随补抓重试 (见下面的恢复分支)
                        logger.info(
                            "rescue failure marked permanent",
                            site=item.site,
                            metadata_id=metadata_id,
                            reason=permanent,
                        )
                    if item.reason in NO_REQUEST_REASONS or (item.site, item.reason) in NO_REQUEST_SITE_REASONS:
                        continue
                    if revived_before and permanent is not None:
                        continue  # 复活后补抓又失败: 回到固定失败, 不计站点健康 (次数也不清零)
                    health = health or RescueSiteHealth(site=item.site)
                    health.consecutive_failures += 1
                    health.last_failure_at = stamp
                    if health.faulty_since is None and health.consecutive_failures >= fault_threshold:
                        health.faulty_since = stamp
                        faulty.append(item.site)
                    session.add(health)
                    continue
                answered.append(item.site)
                if permanent is not None and row is not None and row.resolved_at is None:
                    # (fork) 之前请求失败过的片, 存档站答复「存档页不是该作品 / 没有这部片」: 记成固定失败 (不结案), 界面提示、不再自动补抓
                    row.status, row.reason, row.task_id, row.last_failed_at = (
                        PERMANENT_STATUS,
                        permanent,
                        task_id,
                        stamp,
                    )
                    session.add(row)
                    logger.info(
                        "rescue failure marked permanent", site=item.site, metadata_id=metadata_id, reason=permanent
                    )
                elif row is not None and row.resolved_at is None:
                    row.resolved_at = stamp
                    row.resolved_by = "not_found" if item.status == "not_found" else "answered"
                    session.add(row)
                health = health or RescueSiteHealth(site=item.site)
                if health.faulty_since is not None:
                    streak_start = health.last_success_at  # 这一串连续失败从上次答复之后算起 (从没答复过 = 不设下限)
                    health.faulty_since = None
                    health.last_recovered_at = stamp
                    recovered.append(item.site)
                    revived = await self._revive_permanent_rows(session, item.site, streak_start)
                    if revived:
                        logger.info("rescue permanent rows revived after site recovery", site=item.site, rows=revived)
                health.consecutive_failures = 0
                health.last_success_at = stamp
                session.add(health)
            await session.commit()
        return RescueRecordResult(
            recovered_sites=tuple(dict.fromkeys(recovered)),
            faulty_sites=tuple(dict.fromkeys(faulty)),
            answered_sites=tuple(dict.fromkeys(answered)),
        )

    @staticmethod
    async def _revive_permanent_rows(session: AsyncSession, site: str, streak_start: datetime | None) -> int:
        """站点恢复 (故障后首次有答复): 这个站「请求失败类」的固定失败行 (如 hmv 年龄确认空壳页) 转回暂时失败, 次数清零, 随恢复补抓重试.

        只复活这次故障期间失败的行 (``last_failed_at`` 晚于上次答复, 即连续失败这一串里的): 更早就固定下来的是单片自己的问题, 不是这次故障造成的.
        复活的行记 ``source = "revived"``: 补抓后再失败直接回到固定失败、不计站点健康 (见 ``record_rescue_outcomes``)."""
        reasons = revive_reasons(site)
        if not reasons:
            return 0
        stmt = select(RescueFailure).where(
            RescueFailure.site == site,
            RescueFailure.status == PERMANENT_STATUS,
            col(RescueFailure.resolved_at).is_(None),
            col(RescueFailure.reason).in_(reasons),
        )
        if streak_start is not None:
            stmt = stmt.where(RescueFailure.last_failed_at > streak_start)
        rows = (await session.exec(stmt)).all()
        for row in rows:
            row.status, row.retries, row.last_retry_at, row.source = "failed", 0, None, REVIVED_SOURCE
            session.add(row)
        return len(rows)

    async def unresolved_rescue_failures(
        self, site: str | None = None, *, metadata_ids: Collection[int] | None = None, reason: str | None = None
    ) -> list[RescueFailure]:
        stmt = select(RescueFailure).where(col(RescueFailure.resolved_at).is_(None))
        if site is not None:
            stmt = stmt.where(RescueFailure.site == site)
        if reason is not None:
            stmt = stmt.where(RescueFailure.reason == reason)
        if metadata_ids is not None:
            stmt = stmt.where(col(RescueFailure.metadata_id).in_(list(metadata_ids)))
        async with self._session() as session:
            return list((await session.exec(stmt.order_by(col(RescueFailure.last_failed_at)))).all())

    async def unresolved_rescue_failures_for_task(self, task_id: int) -> list[RescueFailure]:
        """(fork) 这个任务记下的未解决失败行 (任务详情列「固定失败 / 下次自动重试」)."""
        async with self._session() as session:
            rows = await session.exec(
                select(RescueFailure)
                .where(
                    RescueFailure.task_id == task_id,
                    col(RescueFailure.resolved_at).is_(None),
                    since_task(col(RescueFailure.last_failed_at), task_id),
                )
                .order_by(col(RescueFailure.site))
            )
            return list(rows.all())

    async def rescue_failed_task_ids(self, task_ids: Collection[int]) -> set[int]:
        """``task_ids`` 里记过未解决的兜底失败行的任务 id (任务列表的「兜底站失败」徽标)."""
        ids = list(dict.fromkeys(task_ids))
        if not ids:
            return set()
        out: set[int] = set()
        async with self._session() as session:
            for start in range(0, len(ids), 500):
                rows = await session.exec(
                    select(col(RescueFailure.task_id)).where(
                        col(RescueFailure.task_id).in_(ids[start : start + 500]),
                        col(RescueFailure.resolved_at).is_(None),
                        ~exists(  # 同号旧任务记的不算
                            select(col(Task.id)).where(
                                col(Task.id) == col(RescueFailure.task_id),
                                col(Task.created_at) > col(RescueFailure.last_failed_at),
                            )
                        ),
                    )
                )
                out.update(tid for tid in rows.all() if tid is not None)
        return out

    async def rescue_failed_counts_by_group(self, group_ids: Sequence[int]) -> dict[int, int]:
        """按组数记过未解决的兜底站失败的任务数; 没有的组不出现 (任务分组里「兜底站失败」筛选的开关依据)."""
        ids = list(dict.fromkeys(group_ids))
        out: dict[int, int] = {}
        if not ids:
            return out
        async with self._session() as session:
            rows = await session.exec(
                select(col(Task.group_id), func.count())
                .where(col(Task.group_id).in_(ids), rescue_failed_clause())
                .group_by(col(Task.group_id))
            )
            for gid, n in rows.all():
                if gid is not None:
                    out[int(gid)] = int(n)
        return out

    async def rescue_failure_count_for_task(self, task_id: int) -> int:
        async with self._session() as session:
            rows = await session.exec(
                select(RescueFailure.id).where(
                    RescueFailure.task_id == task_id, since_task(col(RescueFailure.last_failed_at), task_id)
                )
            )
            return len(rows.all())

    async def resolve_rescue_failures(  # (fork) 想补的字段已被别的站补齐 (``handlers/rescue_filled.py``)
        self, failure_ids: Collection[int], resolved_by: str, *, now: datetime | None = None
    ) -> int:
        """把这些未解决的失败行标成已解决; 返回行数."""
        ids = list(dict.fromkeys(failure_ids))
        if not ids:
            return 0
        stamp = now or datetime.now(UTC)
        total = 0
        async with self._write_session() as session:
            for start in range(0, len(ids), 500):
                result = await session.exec(  # type: ignore[call-overload]
                    update(RescueFailure)
                    .where(
                        col(RescueFailure.id).in_(ids[start : start + 500]), col(RescueFailure.resolved_at).is_(None)
                    )
                    .values(resolved_at=stamp, resolved_by=resolved_by)
                )
                total += result.rowcount
            await session.commit()
        return total

    async def rescue_failure_ids_resolved_by(self, resolved_by: str) -> list[int]:
        """(fork) ``resolved_by`` 标的已解决行 id."""
        async with self._session() as session:
            stmt = select(col(RescueFailure.id)).where(
                col(RescueFailure.resolved_by) == resolved_by, col(RescueFailure.resolved_at).is_not(None)
            )
            return [i for i in (await session.exec(stmt)).all() if i is not None]

    async def reopen_rescue_failures(self, resolved_by: str, ids: Collection[int] | None = None) -> int:
        """撤销: ``resolved_by`` 标的已解决行恢复成未解决 (给了 ``ids`` 只动这些); 返回行数."""
        async with self._write_session() as session:
            matching = [col(RescueFailure.resolved_by) == resolved_by, col(RescueFailure.resolved_at).is_not(None)]
            if ids is not None:
                matching.append(col(RescueFailure.id).in_(list(ids)))
            # Q491: 撤销后这些行和从没结案的分不开, 改之前把行号记下来
            reopened = list((await session.exec(select(RescueFailure.id).where(*matching))).all())
            stmt = update(RescueFailure).where(*matching).values(resolved_at=None, resolved_by="")
            result = await session.exec(stmt)  # type: ignore[call-overload]
            await session.commit()
        if reopened:
            logger.info("rescue failures reopened", resolved_by=resolved_by, count=len(reopened), ids=reopened)
        return result.rowcount

    async def mark_rescue_retried(self, failure_ids: Collection[int], *, now: datetime | None = None) -> None:
        if not failure_ids:
            return
        stamp = now or datetime.now(UTC)
        async with self._write_session() as session:
            await session.exec(  # type: ignore[call-overload]
                update(RescueFailure)
                .where(col(RescueFailure.id).in_(list(failure_ids)))
                .values(retries=RescueFailure.retries + 1, last_retry_at=stamp)
            )
            await session.commit()

    async def rescue_site_health(self) -> list[RescueSiteHealth]:
        async with self._session() as session:
            return list((await session.exec(select(RescueSiteHealth).order_by(col(RescueSiteHealth.site)))).all())
