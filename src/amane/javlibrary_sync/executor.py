"""同步执行: 读三份清单 → 存账号快照与想要清单 → 刷新 Emby 看过 → 只执行用户批准的账号写入 (间隔、预算、取消、账本).

约束:

- 不按规则自动写 (用户 12-28): 账号与本地的不一致列成差异 (``javlibrary_sync.review``), 用户决定后排进 ``javlibrary_decisions``,
  这里只做 ``pending`` 的决定. 写之前按刚读到的账号现状与本地现状再核对一遍: 账号已是目标状态的不写; 本地情况已经变了 (决定不再成立) 的不写.
- 读清单与写入都经 ``SyncGateway``, 每个请求前站点总闸已查过 (账号停用 / 登录熔断 / 请求预算); 预算用完 (``BUDGET_EXHAUSTED``) 就停在当前位置,
  没做的决定保持待执行, 下次接着做.
- 每部片写入前随机间隔 ``interval_min_s``..``interval_max_s`` 秒 (第一部不等); 同一部片的两次写入之间固定隔 ``WRITE_GAP_S`` 秒.
  睡眠与随机数都可注入, 测试不真等.
- 取消 (``CancelledError``) 在任何 ``await`` 处生效; 每次成功写入立即写账本, 取消 / 中断都不丢进度.
  例外: 每次运行的第一部片先不记成「已写成」, 写完后重开详情页核对按钮真的变了 (``WRITE_UNVERIFIED``), 核对过再一并记.
- 每个写请求发出前先在账本记「准备写」(``owned_pending`` / ``watched_pending``); 成功后改成已写成, 站点明确没执行就清掉.
  应答丢失、进程被杀等不知道结果的留着, 下次读完清单按账号现状核实: 已是准备写的值就认作我们写的, 否则丢掉.
  没有「准备写」记录的标记 (用户自己点的) 不认作我们写的.
- 写接口 id 只在页面番号与这部片对得上 (``is_same_number``) 时才用; 对不上的丢弃, 改走检索.
- ``FAVORITE_TYPE_VERIFIED`` 为假时只读清单、存快照, 不写.
- 日志只写番号、动作、结果类别; 不写页面原文, 更不写 cookie.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Protocol

import structlog

from ..crawlers.parsing import is_same_number
from ..db.repos import LedgerEntry, RemoteRow
from ..db.repos.javlibrary_diff import DECISION_DONE, DECISION_FAILED, DECISION_PENDING, DecisionRow
from . import gateway as gateway_module
from .codes import fold_key
from .diffs import CLOUD_WRITES, DiffAction, DiffCategory
from .errors import ItemFailed, StopReason, SyncStopped
from .parse import DetailState, ListEntry, ListKind
from .plan import Action, LibraryFilm, StateKind
from .review import local_state

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..config import JavlibrarySyncConfig
    from ..db.repository import Repository
    from .emby_watched import EmbyReport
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
NUMBER_MISMATCH = "number_mismatch"
SOFT_FAILURES = frozenset({NOT_FOUND, NO_AJAX_ID, NUMBER_MISMATCH})
"""这些失败说明「这部片在站点上对不上」, 不是站点 / 网络出了问题, 不计入连续失败."""
ALREADY = "already"
"""决定不用写: 账号上已经是目标状态."""
LOCAL_CHANGED = "local_changed"
"""决定不再成立: 批准后本地情况变了 (如原本要撤「已拥有」的片下载回来了)."""
CANCEL_TOO_LATE = "cancel_too_late"
"""决定清掉时写请求已经发出: 写成了, 历史里补记."""
_NOT_APPLIED_STOPS = frozenset(
    {
        StopReason.LOGIN_LOST,
        StopReason.WRITE_REJECTED,
        StopReason.BUDGET_EXHAUSTED,
        StopReason.ACCOUNT_SUSPENDED,
        StopReason.SITE_BLOCKED,
        StopReason.SOLVER_UNAVAILABLE,
        StopReason.PARAMS_UNVERIFIED,
    }
)
"""写入时以这些原因停下: 写请求没有被站点执行."""

type Sleep = Callable[[float], Awaitable[None]]
type Progress = Callable[[int, int, str], Awaitable[None]]


class StoredAjaxIds(Protocol):
    async def ajax_id(self, metadata_id: int, number: str) -> tuple[str, str] | None: ...


class Outcome(StrEnum):
    OK = "ok"
    SOFT = "soft"
    """没找到 / 站点上对不上: 不算连续失败."""
    FAILED = "failed"


@dataclass(slots=True)
class SyncReport:
    owned_listed: int = 0
    watched_listed: int = 0
    wanted_listed: int = 0
    planned_add: int = 0
    planned_remove: int = 0
    added: int = 0
    removed: int = 0
    failed: int = 0
    failures: dict[str, int] = field(default_factory=dict)
    wanted_added: int = 0
    wanted_removed: int = 0
    ajax_sources: dict[str, int] = field(default_factory=dict)
    """写接口 id 的来源 (账本 / 影片快照 / 留存页面 / 详情页 / 检索) -> 部数."""
    ajax_discarded: int = 0
    """番号对不上而丢弃重取的写接口 id 数."""
    emby: EmbyReport | None = None
    stopped: StopReason | None = None

    def fail(self, category: str) -> None:
        self.failed += 1
        self.failures[category] = self.failures.get(category, 0) + 1


def _ids(actions: list[Action]) -> list[int]:
    return [i for a in actions for i in a.decision_ids]


def _holds(kind: StateKind, add: bool, owned: bool, watched: bool) -> bool:
    """决定还成立: 本地现状和要写进账号的值一致."""
    return (watched if kind is StateKind.WATCHED else owned) is add


class SyncExecutor:
    def __init__(
        self,
        repo: Repository,
        gateway: SyncGateway,
        cfg: JavlibrarySyncConfig,
        *,
        stored: StoredAjaxIds | None = None,
        refresh_watched: Callable[[], Awaitable[EmbyReport]] | None = None,
        is_enabled: Callable[[], bool] | None = None,
        progress: Progress | None = None,
        sleep: Sleep = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._gateway = gateway
        self._cfg = cfg
        self._stored = stored
        self._refresh_watched = refresh_watched
        self._is_enabled = is_enabled
        self._progress = progress
        self._sleep = sleep
        self._uniform = uniform
        self._now = now
        self.report = SyncReport()
        self._requests = 0
        self._verified = False
        """本次运行是否已核对过一次写入 (第一部写完后重开详情页看按钮变了没有)."""
        self._decisions: dict[int, DecisionRow] = {}
        """开跑时读到的待执行决定; 写请求发出后决定被清掉的, 按它补历史."""
        self._codes: dict[str, str] = {}
        """账号清单里读到的 折叠番号 (``fold_key``) → 站内编号 (免去搜索)."""

    # --- 读 ---

    async def _pace(self, low: int, high: int) -> None:
        """本次运行里第二个及以后的请求前随机等待."""
        if self._requests:
            await self._sleep(self._uniform(low, high))
        self._requests += 1

    async def _read_list(self, kind: ListKind) -> list[ListEntry]:
        """读全一份清单; 读不全 (该有条目的页解析出 0 条, 或条数少于页首的清单总数) 整个任务停, 不拿半份清单当快照."""
        cfg = self._cfg
        entries: list[ListEntry] = []
        page, last, total = 1, 1, None
        while page <= last:
            await self._pace(cfg.list_interval_min_s, cfg.list_interval_max_s)
            got = await self._gateway.fetch_list(kind, page)
            if page == 1:
                last, total = got.last_page, got.total
            if not got.entries and (last > 1 or total):
                logger.warning("javlibrary sync list incomplete", list=kind.value, page=page, read=len(entries))
                raise SyncStopped(StopReason.PAGE_UNRECOGNIZED)
            entries.extend(got.entries)
            page += 1
        if total is not None and len(entries) < total:
            logger.warning("javlibrary sync list incomplete", list=kind.value, read=len(entries), total=total)
            raise SyncStopped(StopReason.PAGE_UNRECOGNIZED)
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
        ledger = await self._repo.javlibrary_ledger()
        owned = await self._read_list(ListKind.OWNED)
        watched = await self._read_list(ListKind.WATCHED)
        wanted = await self._read_list(ListKind.WANTED)
        report.owned_listed, report.watched_listed, report.wanted_listed = len(owned), len(watched), len(wanted)
        for entry in (*owned, *watched, *wanted):
            self._codes.setdefault(fold_key(entry.number), entry.video_code)
        # 清单完整读完才存快照、对账想要清单 (读了一半会把没读到的当成取消了).
        await self._repo.javlibrary_remote_replace(_snapshot(owned, watched, wanted))
        report.wanted_added, report.wanted_removed = await self._repo.javlibrary_wanted_replace(
            (e.number, e.video_code) for e in wanted
        )
        await self._reconcile_pending(ledger, [e.number for e in owned], [e.number for e in watched])
        if self._refresh_watched is not None:
            report.emby = await self._refresh_watched()

        actions = await self._approved_actions(
            {fold_key(e.number) for e in owned}, {fold_key(e.number) for e in watched}
        )
        report.planned_add = sum(1 for a in actions if a.add)
        report.planned_remove = sum(1 for a in actions if not a.add)
        logger.info("javlibrary sync planned", add=report.planned_add, remove=report.planned_remove)
        if actions and not gateway_module.FAVORITE_TYPE_VERIFIED:
            # 写接口参数还没实测核对: 清单读了、快照存了, 但不写.
            raise SyncStopped(StopReason.PARAMS_UNVERIFIED)

        by_film: dict[str, list[Action]] = {}
        for action in actions:
            by_film.setdefault(action.number, []).append(action)
        view = await self._repo.javlibrary_library_view()
        total = len(by_film)
        consecutive = 0
        for done, (key, film_actions) in enumerate(by_film.items()):
            if self._is_enabled is not None and not self._is_enabled():
                raise SyncStopped(StopReason.DISABLED)
            if await self._skip_recent_not_found(ledger.get(key)):
                await self._repo.javlibrary_decision_finish(_ids(film_actions), DECISION_FAILED, NOT_FOUND)
                continue
            if self._progress is not None:
                await self._progress(done, total, key)
            await self._sleep_between_films()
            # 等待期间用户可能在历史里清掉了 (= 取消), 清掉的不写
            film_actions = await self._still_pending(film_actions)
            if not film_actions:
                continue
            film_actions = await self._recheck_local(key, film_actions)
            if not film_actions:
                continue
            outcome = await self._sync_film(
                key,
                film_actions,
                view.films.get(key),
                (view.ajax_ids.get(key), view.page_numbers.get(key)),
                ledger.get(key),
                self._codes.get(fold_key(key)),
            )
            if outcome is Outcome.OK:
                consecutive = 0
            elif outcome is Outcome.FAILED:
                consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                raise SyncStopped(StopReason.TOO_MANY_FAILURES)

    async def _approved_actions(self, owned: set[str], watched: set[str]) -> list[Action]:
        """待执行的决定 → 要写的动作. ``owned`` / ``watched`` 是刚读到的账号现状 (``fold_key``).

        已是目标状态的记完成不写; 本地情况变了的记失败不写. 动作按番号、状态排序."""
        decisions = await self._repo.javlibrary_decisions([DECISION_PENDING])
        if not decisions:
            return []
        self._decisions = {d.id: d for d in decisions}
        local = await local_state(self._repo)
        actions: dict[tuple[str, StateKind, bool], Action] = {}
        already: list[int] = []
        changed: list[int] = []
        for item in sorted(decisions, key=lambda d: (d.number, d.id)):
            category = DiffCategory(item.category)
            write = CLOUD_WRITES.get((category, DiffAction(item.action)))
            if write is None:
                continue
            kind, add = write
            folded = fold_key(item.number)
            marks = local.marks(folded)
            if not _holds(kind, add, marks.owned, marks.watched):
                changed.append(item.id)
            elif (folded in (owned if kind is StateKind.OWNED else watched)) is add:
                already.append(item.id)
            else:
                key = (folded, kind, add)
                if (prior := actions.get(key)) is None:
                    actions[key] = Action(item.number, kind, add, (item.id,))
                else:
                    actions[key] = replace(prior, decision_ids=(*prior.decision_ids, item.id))
        await self._repo.javlibrary_decision_finish(already, DECISION_DONE, ALREADY)
        await self._repo.javlibrary_decision_finish(changed, DECISION_FAILED, LOCAL_CHANGED)
        return list(actions.values())

    async def _still_pending(self, actions: list[Action]) -> list[Action]:
        """只留决定还在待执行的动作; 合并过的几条里还有一条在就照做."""
        pending = await self._repo.javlibrary_decisions_pending([i for a in actions for i in a.decision_ids])
        return [
            replace(a, decision_ids=ids) for a in actions if (ids := tuple(i for i in a.decision_ids if i in pending))
        ]

    async def _is_pending(self, action: Action) -> bool:
        """这部这种写入的决定还有没有一条在待执行."""
        return bool(await self._still_pending([action]))

    async def _recheck_local(self, key: str, actions: list[Action]) -> list[Action]:
        """写这一部前按番号重算本地拥有 / 看过: 一批要写很久, 开跑时成立的决定中途可能不再成立 (记失败, 不写)."""
        owned, watched = await self._repo.javlibrary_local_marks(fold_key(key))
        kept = [a for a in actions if _holds(a.kind, a.add, owned, watched)]
        if len(kept) < len(actions):
            changed = [a for a in actions if a not in kept]
            await self._repo.javlibrary_decision_finish(_ids(changed), DECISION_FAILED, LOCAL_CHANGED)
            logger.info("javlibrary sync local changed", number=key, count=len(changed))
        return kept

    async def _reconcile_pending(self, ledger: dict[str, LedgerEntry], owned: list[str], watched: list[str]) -> None:
        """上次准备写、没记到结果的: 按刚读完的清单核实, 结果写账本并就地更新 ``ledger``."""
        owned_keys = {fold_key(n) for n in owned}
        watched_keys = {fold_key(n) for n in watched}
        for key, row in list(ledger.items()):
            if row.owned_pending is None and row.watched_pending is None:
                continue
            folded = fold_key(key)
            settled = row
            for kind, pending, listed in (
                (StateKind.OWNED, row.owned_pending, folded in owned_keys),
                (StateKind.WATCHED, row.watched_pending, folded in watched_keys),
            ):
                if pending is None:
                    continue
                if pending == listed:
                    settled = _after_write(settled, kind, pending, self._now())
                    logger.info("javlibrary sync write recovered", number=key, kind=kind.value, add=pending)
                else:
                    settled = _set_pending(settled, kind, None)
            await self._repo.javlibrary_ledger_save(settled)
            ledger[key] = settled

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
        snapshot: tuple[str | None, str | None],
        row: LedgerEntry | None,
        listed_code: str | None,
    ) -> Outcome:
        """做完这部片的全部动作. 站点级中断 (``SyncStopped``) 向上抛 (已完成并核对过的动作已写账本).

        取站内编号 / 写接口 id (``_resolve``) 与这部片的全部写入包在一个独占段里: 段内别的请求不插进来, 写入复用刚打开的那一页."""
        async with self._gateway.film_segment():
            return await self._sync_film_in_segment(key, actions, film, snapshot, row, listed_code)

    async def _sync_film_in_segment(
        self,
        key: str,
        actions: list[Action],
        film: LibraryFilm | None,
        snapshot: tuple[str | None, str | None],
        row: LedgerEntry | None,
        listed_code: str | None,
    ) -> Outcome:
        current = row or LedgerEntry(number=key)
        try:
            current, fetched = await self._resolve(key, film, snapshot, current, listed_code)
        except ItemFailed as failure:
            await self._record_failure(current, failure.category, actions)
            return Outcome.SOFT if failure.category in SOFT_FAILURES else Outcome.FAILED
        ajax_id = current.ajax_id
        if ajax_id is None:  # _resolve 成功时一定有; 守住类型
            await self._record_failure(current, NO_AJAX_ID, actions)
            return Outcome.SOFT
        if fetched:
            await self._sleep(WRITE_GAP_S)  # 刚请求过站点: 写入前再隔一会儿
        # ``current`` 只含已核对过的结果与「准备写」; 本次运行第一部的成功写入先记在 ``unverified``, 核对过再并入.
        unverified: list[Action] = []
        written: list[Action] = []
        for index, action in enumerate(actions):
            if index:
                await self._sleep(WRITE_GAP_S)
            # 取编号、写入间隔都要等: 每次写之前再看一眼决定是否已取消
            if not (live := await self._still_pending([action])):
                continue
            action = live[0]
            current = _set_pending(current, action.kind, action.add)
            await self._repo.javlibrary_ledger_save(current)
            try:
                sent = await self._gateway.write(
                    action.kind,
                    ajax_id,
                    add=action.add,
                    video_code=current.video_code,
                    confirm=partial(self._is_pending, action),
                )
            except SyncStopped as stop:
                if stop.reason in _NOT_APPLIED_STOPS:
                    await self._repo.javlibrary_ledger_save(_set_pending(current, action.kind, None))
                else:  # 不知道写没写成
                    await self._restore_deleted(action, DECISION_FAILED, stop.reason.value)
                raise
            except ItemFailed as failure:
                logger.warning(
                    "javlibrary sync write failed",
                    number=key,
                    kind=action.kind.value,
                    add=action.add,
                    result=failure.category,
                )
                if _not_applied(failure.category):
                    current = _set_pending(current, action.kind, None)
                else:
                    await self._restore_deleted(action, DECISION_FAILED, failure.category)
                if unverified:  # 前面写的还没核对: 核对过才记「已写成」
                    try:
                        current = await self._confirm_writes(key, unverified, current)
                    except SyncStopped:
                        await self._record_failure(current, failure.category, [action])
                        raise
                await self._record_failure(current, failure.category, [action])
                return Outcome.FAILED
            if not sent:  # 网关发请求前发现已取消: 什么都没写, 不计失败
                current = _set_pending(current, action.kind, None)
                await self._repo.javlibrary_ledger_save(current)
                continue
            written.append(action)
            if self._verified:
                current = _after_write(current, action.kind, action.add, self._now())
                await self._repo.javlibrary_ledger_save(current)
                await self._written(current, action)
            else:
                unverified.append(action)
            logger.info("javlibrary sync write", number=key, kind=action.kind.value, add=action.add, result="ok")
        if not written:
            await self._repo.javlibrary_ledger_save(current)  # 站内编号已查到, 记下
            return Outcome.SOFT
        if not self._verified:
            await self._confirm_writes(key, written, current)
        return Outcome.OK

    async def _confirm_writes(self, key: str, actions: list[Action], row: LedgerEntry) -> LedgerEntry:
        """本次运行第一部的写入: 重开详情页核对, 过了才记账本、计数、决定记完成. 返回更新后的账本行."""
        try:
            await self._verify_first_write(key, actions, row)
        except SyncStopped as stop:
            for action in actions:  # 请求发出去了、没核对上
                await self._restore_deleted(action, DECISION_FAILED, stop.reason.value)
            raise
        self._verified = True
        for action in actions:
            row = _after_write(row, action.kind, action.add, self._now())
        await self._repo.javlibrary_ledger_save(row)
        for action in actions:
            await self._written(row, action)
        return row

    async def _written(self, row: LedgerEntry, action: Action) -> None:
        """一个写入已确认: 计数、账号快照跟上、决定记完成."""
        if action.add:
            self.report.added += 1
        else:
            self.report.removed += 1
        await self._repo.javlibrary_remote_set(
            action.number,
            video_code=row.video_code,
            owned=action.add if action.kind is StateKind.OWNED else None,
            watched=action.add if action.kind is StateKind.WATCHED else None,
        )
        await self._repo.javlibrary_decision_finish(action.decision_ids, DECISION_DONE)
        await self._restore_deleted(action, DECISION_DONE, CANCEL_TOO_LATE)

    async def _restore_deleted(self, action: Action, status: str, error: str) -> None:
        rows = [self._decisions[i] for i in action.decision_ids if i in self._decisions]
        await self._repo.javlibrary_decision_restore(rows, status, error)

    async def _verify_first_write(self, key: str, actions: list[Action], row: LedgerEntry) -> None:
        """本次运行第一部写完后重开详情页, 对应按钮必须真的变成写入的状态; 否则立即停 (写接口参数或应答判定有问题)."""
        await self._sleep(WRITE_GAP_S)
        try:
            if row.video_code:
                detail = await self._gateway.fetch_detail(row.video_code)
            else:
                detail = (await self._gateway.search(key)).detail
        except ItemFailed as failure:
            logger.warning("javlibrary sync verify failed", number=key, result=failure.category)
            raise SyncStopped(StopReason.WRITE_UNVERIFIED) from failure
        if detail is None or not detail.number or not is_same_number(detail.number, key):
            logger.warning("javlibrary sync verify failed", number=key, result="page_mismatch")
            raise SyncStopped(StopReason.WRITE_UNVERIFIED)
        for action in actions:
            shown = {
                StateKind.OWNED: detail.owned,
                StateKind.WATCHED: detail.watched,
                StateKind.WANTED: detail.subscribed,
            }[action.kind]
            if shown != action.add:
                logger.warning(
                    "javlibrary sync verify failed",
                    number=key,
                    kind=action.kind.value,
                    add=action.add,
                    result="unchanged",
                )
                raise SyncStopped(StopReason.WRITE_UNVERIFIED)

    async def _resolve(
        self,
        key: str,
        film: LibraryFilm | None,
        snapshot: tuple[str | None, str | None],
        row: LedgerEntry,
        listed_code: str | None,
    ) -> tuple[LedgerEntry, bool]:
        """补全这部片的站内编号与写接口 id: 账本 → 影片快照 → 留存页面 → 详情页 / 检索 (网络, 每部至多取一次, 取到写账本).

        每个来源的页面番号都要与 ``key`` 对得上 (``is_same_number``), 对不上的丢弃 (账本里已存的也一样, 会被新取到的替换).
        返回 (账本行, 是否请求过站点). 请求前不另等 (写入前每部片的间隔已等过), 检索与详情页之间隔 ``WRITE_GAP_S``.
        """
        sources = self.report.ajax_sources
        code = row.video_code or (film.video_code if film else None) or listed_code
        if row.ajax_id:
            if row.page_number and is_same_number(row.page_number, key):
                sources["ledger"] = sources.get("ledger", 0) + 1
                return replace(row, video_code=code), False
            # 账本里的 id 来历不明或对应的是别的片: 丢弃, 连同它带来的站内编号.
            self.report.ajax_discarded += 1
            logger.warning("javlibrary sync ajax id discarded", number=key, source="ledger")
            row = replace(row, ajax_id=None, page_number=None, video_code=None)
            code = (film.video_code if film else None) or listed_code
        snap_id, snap_number = snapshot
        if snap_id and snap_number:
            if is_same_number(snap_number, key):
                sources["snapshot"] = sources.get("snapshot", 0) + 1
                return await self._remember(row, code, snap_id, snap_number), False
            self.report.ajax_discarded += 1
            logger.warning("javlibrary sync ajax id discarded", number=key, source="snapshot")
        if self._stored is not None and film is not None and film.metadata_id is not None:
            found = await self._stored.ajax_id(film.metadata_id, key)
            if found is not None:
                sources["stored_page"] = sources.get("stored_page", 0) + 1
                return await self._remember(row, code, found[0], found[1]), False
        # 网络: 已知站内编号直接开详情页 (页面番号对不上就当这个编号错了, 改走检索); 否则按番号检索
        # (唯一命中时检索结果就是详情页, 省一次请求).
        detail: DetailState | None = None
        source = "detail"
        if code is not None:
            detail = await self._gateway.fetch_detail(code)
            if not _page_matches(detail, key):
                detail, code = None, None
                self.report.ajax_discarded += 1
                logger.warning("javlibrary sync site code discarded", number=key)
                await self._sleep(WRITE_GAP_S)
        if detail is None:
            hit = await self._gateway.search(key)
            if hit.detail is not None:
                detail, source = hit.detail, "search"
            elif hit.video_code is not None:
                code = hit.video_code
                await self._sleep(WRITE_GAP_S)
                detail = await self._gateway.fetch_detail(code)
            else:
                raise ItemFailed(NOT_FOUND)
            if not _page_matches(detail, key):
                raise ItemFailed(NUMBER_MISMATCH)
        if detail.ajax_id is None:
            raise ItemFailed(NO_AJAX_ID)
        sources[source] = sources.get(source, 0) + 1
        return await self._remember(row, detail.video_code or code, detail.ajax_id, detail.number), True

    async def _remember(self, row: LedgerEntry, code: str | None, ajax_id: str, page_number: str | None) -> LedgerEntry:
        """取到写接口 id 就写账本 (连同页面番号), 下次不再取."""
        updated = replace(row, video_code=code, ajax_id=ajax_id, page_number=page_number)
        await self._repo.javlibrary_ledger_save(updated)
        return updated

    async def _record_failure(self, row: LedgerEntry, category: str, actions: list[Action]) -> None:
        self.report.fail(category)
        await self._repo.javlibrary_ledger_save(replace(row, last_error=category))
        await self._repo.javlibrary_decision_finish(_ids(actions), DECISION_FAILED, category)


def _page_matches(detail: DetailState, key: str) -> bool:
    return bool(detail.number) and is_same_number(detail.number or "", key)


def _not_applied(category: str) -> bool:
    """单部写入的这类失败说明站点没有执行写请求 (超时、5xx、认不出的应答等不算: 可能已经执行)."""
    if category.startswith("site_error_") or category in {NO_AJAX_ID, "parse_error"}:
        return True
    return category.startswith("http_4") and category != "http_408"


def _set_pending(row: LedgerEntry, kind: StateKind, value: bool | None) -> LedgerEntry:
    if kind is StateKind.OWNED:
        return replace(row, owned_pending=value)
    if kind is StateKind.WANTED:
        raise ValueError("想要不记进同步账本")
    return replace(row, watched_pending=value)


def _after_write(row: LedgerEntry, kind: StateKind, add: bool, now: datetime) -> LedgerEntry:
    """写入成功后的账本行: 记下我们写入的状态, 清掉上次的错误."""
    if kind is StateKind.OWNED:
        return replace(row, owned=add, owned_pending=None, synced_at=now, last_error=None)
    if kind is StateKind.WANTED:
        raise ValueError("想要不记进同步账本")
    return replace(row, watched=add, watched_pending=None, synced_at=now, last_error=None)


def _snapshot(owned: list[ListEntry], watched: list[ListEntry], wanted: list[ListEntry]) -> list[RemoteRow]:
    """三份清单合成快照: 同一番号 (``fold_key``) 一行."""
    rows: dict[str, RemoteRow] = {}
    for flag, entries in (("owned", owned), ("watched", watched), ("wanted", wanted)):
        for entry in entries:
            folded = fold_key(entry.number)
            row = rows.get(folded) or RemoteRow(number=entry.number, video_code=entry.video_code)
            rows[folded] = replace(row, **{flag: True})
    return list(rows.values())
