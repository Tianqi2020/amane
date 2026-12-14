"""同步执行: 读三份清单 → 算动作 → 逐部写入 (间隔、预算、取消、账本).

约束:

- 读清单与写入都经 ``SyncGateway``, 每个请求前站点总闸已查过 (账号停用 / 登录熔断 / 请求预算); 预算用完 (``BUDGET_EXHAUSTED``) 就停在当前位置,
  下次运行从现状重新计算, 已完成的动作不会重复 (「已经是目标状态的不写」).
- 每部片写入前随机间隔 ``interval_min_s``..``interval_max_s`` 秒 (第一部不等); 同一部片的两次写入之间固定隔 ``WRITE_GAP_S`` 秒.
  睡眠与随机数都可注入, 测试不真等.
- 取消 (``CancelledError``) 在任何 ``await`` 处生效; 每次成功写入立即写账本, 取消 / 中断都不丢进度.
- 日志只写番号、动作、结果类别; 不写页面原文, 更不写 cookie.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

import structlog

from ..db.repos import LedgerEntry
from .codes import number_key
from .errors import ItemFailed, StopReason, SyncStopped
from .parse import ListEntry, ListKind
from .plan import Action, FilmStatus, LibraryFilm, StateKind, plan_actions

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..config import JavlibrarySyncConfig
    from ..db.repository import Repository
    from .gateway import SyncGateway

logger = structlog.get_logger()

WRITE_GAP_S = 3.0
"""同一部片的两次写入之间的固定间隔 (秒)."""
MAX_CONSECUTIVE_FAILURES = 5
"""连续这么多部失败就停 (多半是站点或登录有问题, 继续只会打扰站点)."""
NOT_FOUND_RETRY = timedelta(days=7)
"""站点上没找到的片隔多久再搜一次 (每次搜索占一个请求预算)."""
NOT_FOUND = "not_found"
NO_AJAX_ID = "no_ajax_id"

type Sleep = Callable[[float], Awaitable[None]]
type Progress = Callable[[int, int, str], Awaitable[None]]


class StoredAjaxIds(Protocol):
    async def ajax_id(self, metadata_id: int) -> str | None: ...


@dataclass(slots=True)
class SyncReport:
    owned_listed: int = 0
    watched_listed: int = 0
    wanted_listed: int = 0
    planned_add: int = 0
    planned_remove: int = 0
    deleted_pending: int = 0
    """片库里已删、账号上仍有我们标过的标记, 而 ``include_deleted`` 未决定的片数."""
    added: int = 0
    removed: int = 0
    failed: int = 0
    failures: dict[str, int] = field(default_factory=dict)
    wanted_added: int = 0
    wanted_removed: int = 0
    ajax_sources: dict[str, int] = field(default_factory=dict)
    """写接口 id 的来源 (账本 / 影片快照 / 留存页面 / 详情页 / 检索) -> 部数."""
    stopped: StopReason | None = None

    def fail(self, category: str) -> None:
        self.failed += 1
        self.failures[category] = self.failures.get(category, 0) + 1


class SyncExecutor:
    def __init__(
        self,
        repo: Repository,
        gateway: SyncGateway,
        cfg: JavlibrarySyncConfig,
        *,
        stored: StoredAjaxIds | None = None,
        progress: Progress | None = None,
        sleep: Sleep = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._gateway = gateway
        self._cfg = cfg
        self._stored = stored
        self._progress = progress
        self._sleep = sleep
        self._uniform = uniform
        self._now = now
        self.report = SyncReport()
        self._requests = 0
        self._codes: dict[str, str] = {}
        """账号清单里读到的 番号 → 站内编号 (免去搜索)."""

    # --- 读 ---

    async def _pace(self, low: int, high: int) -> None:
        """本次运行里第二个及以后的请求前随机等待."""
        if self._requests:
            await self._sleep(self._uniform(low, high))
        self._requests += 1

    async def _read_list(self, kind: ListKind) -> list[ListEntry]:
        cfg = self._cfg
        entries: list[ListEntry] = []
        page, last = 1, 1
        while page <= last:
            await self._pace(cfg.list_interval_min_s, cfg.list_interval_max_s)
            got = await self._gateway.fetch_list(kind, page)
            if page == 1:
                last = got.last_page
            if not got.entries:
                break
            entries.extend(got.entries)
            page += 1
        return entries

    # --- 总流程 ---

    async def run(self) -> SyncReport:
        report = self.report
        try:
            await self._run()
        except SyncStopped as stop:
            report.stopped = stop.reason
            logger.warning("javlibrary sync stopped", reason=stop.reason.value)
        return report

    async def _run(self) -> None:
        report = self.report
        view = await self._repo.javlibrary_library_view()
        ledger = await self._repo.javlibrary_ledger()
        owned = await self._read_list(ListKind.OWNED)
        watched = await self._read_list(ListKind.WATCHED)
        wanted = await self._read_list(ListKind.WANTED)
        report.owned_listed, report.watched_listed, report.wanted_listed = len(owned), len(watched), len(wanted)
        for entry in (*owned, *watched, *wanted):
            self._codes.setdefault(number_key(entry.number), entry.video_code)
        # 清单完整读完才对账想要清单 (读了一半会把没读到的当成取消了想要).
        report.wanted_added, report.wanted_removed = await self._repo.javlibrary_wanted_replace(
            (e.number, e.video_code) for e in wanted
        )

        marked = [key for key, row in ledger.items() if row.owned or row.watched]
        plan = plan_actions(
            view.films,
            marked,
            {number_key(e.number) for e in owned},
            {number_key(e.number) for e in watched},
            self._cfg.include_deleted,
        )
        report.deleted_pending = plan.deleted_pending
        report.planned_add = sum(1 for a in plan.actions if a.add)
        report.planned_remove = sum(1 for a in plan.actions if not a.add)
        logger.info(
            "javlibrary sync planned",
            add=report.planned_add,
            remove=report.planned_remove,
            deleted_pending=plan.deleted_pending,
        )

        by_film: dict[str, list[Action]] = {}
        for action in plan.actions:
            by_film.setdefault(action.number, []).append(action)
        total = len(by_film)
        consecutive = 0
        for done, (key, actions) in enumerate(by_film.items()):
            if await self._skip_recent_not_found(ledger.get(key)):
                continue
            if self._progress is not None:
                await self._progress(done, total, key)
            await self._sleep_between_films()
            ok = await self._sync_film(key, actions, view.films.get(key), view.ajax_ids.get(key), ledger.get(key))
            consecutive = 0 if ok else consecutive + 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                raise SyncStopped(StopReason.TOO_MANY_FAILURES)

    async def _sleep_between_films(self) -> None:
        cfg = self._cfg
        await self._pace(cfg.interval_min_s, cfg.interval_max_s)

    async def _skip_recent_not_found(self, row: LedgerEntry | None) -> bool:
        if row is None or row.last_error != NOT_FOUND or row.updated_at is None:
            return False
        updated = row.updated_at if row.updated_at.tzinfo else row.updated_at.replace(tzinfo=UTC)
        return self._now() - updated < NOT_FOUND_RETRY

    # --- 单部 ---

    async def _sync_film(
        self,
        key: str,
        actions: list[Action],
        film: LibraryFilm | None,
        raw_ajax_id: str | None,
        row: LedgerEntry | None,
    ) -> bool:
        """做完这部片的全部动作; 返回是否没出错. 站点级中断 (``SyncStopped``) 向上抛 (已完成的动作已写账本)."""
        current = row or LedgerEntry(number=key)
        try:
            current, fetched = await self._resolve(key, film, raw_ajax_id, current)
        except ItemFailed as failure:
            await self._record_failure(current, failure.category)
            return False
        ajax_id = current.ajax_id
        if ajax_id is None:  # _resolve 成功时一定有; 守住类型
            await self._record_failure(current, "no_ajax_id")
            return False
        if fetched:
            await self._sleep(WRITE_GAP_S)  # 刚请求过站点: 写入前再隔一会儿
        for index, action in enumerate(actions):
            if index:
                await self._sleep(WRITE_GAP_S)
            try:
                await self._gateway.write(action.kind, ajax_id, add=action.add)
            except ItemFailed as failure:
                logger.warning(
                    "javlibrary sync write failed",
                    number=key,
                    kind=action.kind.value,
                    add=action.add,
                    result=failure.category,
                )
                await self._record_failure(current, failure.category)
                return False
            current = _after_write(current, action, self._now())
            await self._repo.javlibrary_ledger_save(current)
            if action.add:
                self.report.added += 1
            else:
                self.report.removed += 1
            logger.info("javlibrary sync write", number=key, kind=action.kind.value, add=action.add, result="ok")
        if actions[0].status is FilmStatus.DELETED and not current.owned and not current.watched:
            # 删掉的片已撤干净: 账本行不再需要 (留着只会一直算作「已删除」).
            await self._repo.javlibrary_ledger_drop([key])
        return True

    async def _resolve(
        self, key: str, film: LibraryFilm | None, raw_ajax_id: str | None, row: LedgerEntry
    ) -> tuple[LedgerEntry, bool]:
        """补全这部片的站内编号与写接口 id: 账本 → 影片快照 → 留存页面 → 详情页 / 检索 (网络, 每部至多取一次, 取到写账本).

        返回 (账本行, 是否请求过站点). 请求前不另等 (写入前每部片的间隔已等过), 检索与详情页之间隔 ``WRITE_GAP_S``.
        """
        sources = self.report.ajax_sources
        code = row.video_code or (film.video_code if film else None) or self._codes.get(key)
        if row.ajax_id:
            sources["ledger"] = sources.get("ledger", 0) + 1
            return replace(row, video_code=code), False
        if raw_ajax_id:
            sources["snapshot"] = sources.get("snapshot", 0) + 1
            return await self._remember(row, code, raw_ajax_id), False
        if self._stored is not None and film is not None and film.metadata_id is not None:
            found = await self._stored.ajax_id(film.metadata_id)
            if found:
                sources["stored_page"] = sources.get("stored_page", 0) + 1
                return await self._remember(row, code, found), False
        # 网络: 已知站内编号直接开详情页; 否则按番号检索 (唯一命中时检索结果就是详情页, 省一次请求).
        detail = None
        if code is not None:
            detail = await self._gateway.fetch_detail(code)
            source = "detail"
        else:
            hit = await self._gateway.search(key)
            if hit.detail is not None:
                detail, source = hit.detail, "search"
            elif hit.video_code is not None:
                code = hit.video_code
                await self._sleep(WRITE_GAP_S)
                detail = await self._gateway.fetch_detail(code)
                source = "detail"
            else:
                raise ItemFailed(NOT_FOUND)
        if detail.ajax_id is None:
            raise ItemFailed(NO_AJAX_ID)
        sources[source] = sources.get(source, 0) + 1
        return await self._remember(row, detail.video_code or code, detail.ajax_id), True

    async def _remember(self, row: LedgerEntry, code: str | None, ajax_id: str) -> LedgerEntry:
        """取到写接口 id 就写账本, 下次不再取."""
        updated = replace(row, video_code=code, ajax_id=ajax_id)
        await self._repo.javlibrary_ledger_save(updated)
        return updated

    async def _record_failure(self, row: LedgerEntry, category: str) -> None:
        self.report.fail(category)
        await self._repo.javlibrary_ledger_save(replace(row, last_error=category))


def _after_write(row: LedgerEntry, action: Action, now: datetime) -> LedgerEntry:
    """写入成功后的账本行: 记下我们写入的状态, 清掉上次的错误."""
    if action.kind is StateKind.OWNED:
        return replace(row, owned=action.add, synced_at=now, last_error=None)
    return replace(row, watched=action.add, synced_at=now, last_error=None)
