"""论坛任务执行: 同步追踪项 → 读次数 → 逐个到期番号搜帖、下载附件、抽出链接 (间隔、次数、停止条件).

约束:

- 所有站点请求经 ``ForumGateway``; 请求之间随机间隔 ``request_gap_min_s``..``request_gap_max_s`` 秒 (第一个请求不等). 睡眠与随机数可注入, 测试不真等.
- 不设每天总上限, 只受各板块的次数限制: 板块今日剩余 <= 0、或已用次数 >= ``daily_limit_per_board`` 就跳过, 留到次日. 同一个次数池的几个板块共用一个已用次数 (按池记, 不按板块累加).
- ``daily_limit_per_board`` 为 0 = 不下载, 此时搜索也没有意义: 整次直接跳过 (不发任何请求, 追踪项不变).
- 追踪项同步: 想要清单为空 (没同步过 / 清单被清空) 时不删任何想要来源的追踪项.
- 每个候选帖只下载一次 (按帖子 id 记表); 遇到 ``login_required`` / ``challenge_required`` 整个任务停止, 不重试轰炸.
- 下载物是不可信数据 (见 ``extract``); 日志只写番号、帖子 id 与结果类别, 不写页面文本.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..db.holds import HoldListState
from ..db.repos import LinkRow, ResourceRow, TrackingRow
from .backfill import MARKER_NAME, backfill_local
from .codes import number_key, safe_dir_name, title_matches_number
from .errors import ForumStopped, ItemFailed, StopReason
from .extract import ArchiveRejected, extract_attachment, extract_text
from .gateway import MAX_ATTACHMENT_BYTES, Downloaded
from .hub import DOWNLOADS_SUBDIR
from .ingest import relative_path, store_extraction
from .plan import (
    ORIGIN_DOWNLOAD,
    ORIGIN_MANUAL,
    ORIGIN_WANTED,
    RESULT_BELOW_TARGET,
    RESULT_EXPIRED,
    RESULT_FAILED,
    RESULT_FOUND,
    RESULT_NO_CANDIDATES,
    RESULT_QUOTA_SKIPPED,
    initial_schedule,
    next_after_search,
)
from .target import links_meet_target

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ..config import ForumConfig
    from ..db.repository import Repository
    from .gateway import ForumGateway
    from .parse import ResourcePage, SearchHit, Wallet

logger = structlog.get_logger()

MAX_CONSECUTIVE_FAILURES = 5
"""连续这么多个项目失败就停 (多半是站点或登录有问题, 继续只会打扰站点)."""
DOWNLOADS_DIR = DOWNLOADS_SUBDIR
"""下载物与二维码图片放在 ``<data_dir>/forum-downloads/<番号>/<帖子 id>/`` 下."""

RESULT_NO_LINKS = "no_links"

type Sleep = Callable[[float], Awaitable[None]]
type Progress = Callable[[int, int, str], Awaitable[None]]


SUBTITLE_BOARD_MARKS = ("外挂字幕", "外掛字幕")
"""板块名含这些词的是「外挂字幕」板块 (只认这个全名, 免得别的含「字幕」的板块也被提前), 那里的帖附件 zip 里有字幕文件: 优先下载 (用户 12-16: 有外挂字幕的版本优先)."""


def subtitle_first(hits: Sequence[SearchHit]) -> list[SearchHit]:
    """候选帖排序: 板块名含「外挂字幕」的在前, 其余保持原顺序 (稳定排序); 次数不够时优先把次数花在字幕帖上."""
    return sorted(hits, key=lambda hit: not any(mark in (hit.board_name or "") for mark in SUBTITLE_BOARD_MARKS))


@dataclass(frozen=True, slots=True)
class BoardUsage:
    board_id: str
    name: str
    daily_limit: int | None
    """站方每日上限; ``None`` = 没读到 (次数数据读不到时), 界面显示「未知」."""
    used: int

    @property
    def remaining(self) -> int | None:
        return None if self.daily_limit is None else max(0, self.daily_limit - self.used)


@dataclass(slots=True)
class ForumReport:
    searched: int = 0
    candidates: int = 0
    downloaded: int = 0
    skipped_quota: int = 0
    skipped_paid: int = 0
    """附件要花点数而没点下载的帖子数."""
    skipped_no_permission: int = 0
    """附件写明没有下载资格而没点下载的帖子数 (每周再看一次)."""
    links: int = 0
    errors: int = 0
    failures: dict[str, int] = field(default_factory=dict)
    stopped: StopReason | None = None
    boards: list[BoardUsage] = field(default_factory=list)
    reset_at: datetime | None = None
    held: int = 0  # (fork) 暂停处理而没有搜 / 下的番号数
    numbers_total: int = 0
    found_numbers: list[str] = field(default_factory=list)
    skipped: str | None = None
    """整次没有运行的原因 (设置让它不必运行); 运行了为空."""

    def fail(self, category: str) -> None:
        self.errors += 1
        self.failures[category] = self.failures.get(category, 0) + 1


class ForumExecutor:
    def __init__(
        self,
        repo: Repository,
        gateway: ForumGateway,
        cfg: ForumConfig,
        *,
        data_dir: Path,
        is_enabled: Callable[[], bool] | None = None,
        progress: Progress | None = None,
        reconcile: Callable[[], Awaitable[object]] | None = None,
        sleep: Sleep = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._gateway = gateway
        self._cfg = cfg
        self._data_dir = data_dir
        self._is_enabled = is_enabled
        self._progress = progress
        self._reconcile = reconcile
        self._sleep = sleep
        self._uniform = uniform
        self._now = now
        self.report = ForumReport()
        self._requests = 0
        self._used: dict[str, int] = {}
        """次数池 id → 今日已用次数."""
        self._pool_of: dict[str, str] = {}
        self._site_limit: dict[str, int | None] = {}
        self._wallet_read = False  # 会员页没读到任何板块时, 付费判定一律降为 quota_unknown
        self._board_names: dict[str, str] = {}
        self._consecutive = 0
        self._number_failures = 0

    # --- 节奏 ---

    async def _pace(self) -> None:
        """本次运行里第二个及以后的页面请求前随机等待."""
        if self._requests:
            await self._sleep(self._uniform(self._cfg.request_gap_min_s, self._cfg.request_gap_max_s))
        self._requests += 1

    # --- 总流程 ---

    async def run(self, numbers: Sequence[str] | None = None) -> ForumReport:
        """``numbers`` 给了就只搜这些 (手动指定, 立刻搜); 否则处理全部到期的追踪项."""
        try:
            await self._run(numbers)
        except ForumStopped as stop:
            self.report.stopped = stop.reason
            logger.warning("forum search stopped", reason=stop.reason.value)
        finally:
            self.report.boards = self._board_usage()
        return self.report

    async def _run(self, numbers: Sequence[str] | None) -> None:
        # (fork) 要把文件拿进来的流程: 暂停处理清单没就绪就不执行 (读不出来直接抛, 任务失败)
        if (await self._repo.processing_hold_snapshot()).state is not HoldListState.READY:
            self.report.skipped = "暂停处理清单还没初始化, 本次不搜索也不下载"
            return
        manual = [number_key(n) for n in numbers or () if n.strip()]
        await self._sync_tracking(manual)
        await self._backfill()
        await self._reconcile_stops()
        if self._cfg.daily_limit_per_board <= 0:
            self.report.skipped = "每板块每天自动下载次数设成了 0, 本次不搜索也不下载"
            return
        due = await self._due(manual)
        snapshot = await self._repo.processing_hold_snapshot()  # (fork) 排任务时过滤
        self.report.held += sum(1 for row in due if snapshot.holds(row.number))
        due = [row for row in due if not snapshot.holds(row.number)]
        self.report.numbers_total = len(due)
        if not due:
            return
        await self._read_wallet()
        for done, row in enumerate(due):
            if self._is_enabled is not None and not self._is_enabled():
                raise ForumStopped(StopReason.DISABLED)
            if self._progress is not None:
                await self._progress(done, len(due), row.number)
            await self._process(row)

    async def _backfill(self) -> None:
        """存量补处理 (只读本地文件, 不联网): 以前没抽出来的种子 / 字幕按现行规则补上. 出任何问题只记日志."""
        try:
            result = await backfill_local(self._repo, self._data_dir)
            self.report.links += result.links
            facts = await self._repo.forum_link_facts(result.numbers or ())
            for number in sorted(result.numbers or ()):
                row = await self._repo.forum_tracking_get(number)
                if row is not None and not row.found and links_meet_target(facts.get(number, []), self._cfg):
                    await self._repo.forum_tracking_update(
                        number, found=True, next_search_at=None, last_result=RESULT_FOUND
                    )
        except Exception as exc:
            task_issues.warn("论坛存量补处理", "", exc)
            logger.warning("forum backfill crashed", error_class=type(exc).__name__)

    async def _reconcile_stops(self) -> None:
        """每次任务开头按停止条件对账 (片库里已达标的片、链接已达标的追踪项停下, 完成入库的下载请求结束); 出任何问题只记日志."""
        if self._reconcile is None:
            return
        try:
            await self._reconcile()
        except Exception as exc:
            task_issues.warn("按停止条件对账", "", exc)
            logger.warning("forum reconcile crashed", error_class=type(exc).__name__)

    # --- 追踪项 ---

    async def _sync_tracking(self, manual: Sequence[str]) -> None:
        now = self._now()
        wanted = await self._repo.forum_wanted_numbers()
        existing = await self._repo.forum_tracking_all()
        wanted_set = set(wanted)
        # 想要清单是空的 (JavLibrary 还没同步过, 或同步异常得到空表) 时不删: 不能因为读到一张空表就清掉全部追踪项
        gone = (
            [n for n, row in existing.items() if row.origin == ORIGIN_WANTED and n not in wanted_set]
            if wanted_set
            else []
        )
        if gone:
            await self._repo.forum_tracking_delete(gone)
        # 刚取消 / 入库的下载请求, JavLibrary 上我们写的想要还没撤干净: 不能被想要清单拉回追踪
        released = await self._repo.download_release_pending_numbers()
        fresh = [n for n in wanted if n not in existing and n not in released]
        unknown = [
            n
            for n, row in existing.items()
            if row.origin == ORIGIN_WANTED and row.release_date is None and n in wanted_set
        ]
        releases = await self._repo.forum_release_dates([*fresh, *unknown, *manual])
        rows: list[TrackingRow] = []
        for number in fresh:
            release = releases.get(number)
            schedule = initial_schedule(ORIGIN_WANTED, release, now)
            rows.append(
                TrackingRow(
                    number,
                    ORIGIN_WANTED,
                    release,
                    now,
                    schedule.next_search_at,
                    stop_after=schedule.stop_after,
                    last_result=RESULT_EXPIRED if schedule.next_search_at is None else None,
                )
            )
        for number in unknown:
            row = existing[number]
            release = releases.get(number)
            if release is None or row.last_searched_at is not None or row.found:
                continue
            schedule = initial_schedule(ORIGIN_WANTED, release, now)
            rows.append(
                TrackingRow(
                    number,
                    ORIGIN_WANTED,
                    release,
                    row.added_at,
                    schedule.next_search_at,
                    stop_after=schedule.stop_after,
                    last_result=RESULT_EXPIRED if schedule.next_search_at is None else None,
                )
            )
        for number in dict.fromkeys(manual):
            schedule = initial_schedule(ORIGIN_MANUAL, None, now)
            if (current := existing.get(number)) is not None and current.origin == ORIGIN_DOWNLOAD:
                # 下载列表接管的番号: 来源不改成手动 (取消时要还原), 只让它立即到期
                await self._repo.forum_tracking_update(
                    number, found=False, next_search_at=schedule.next_search_at, stop_after=schedule.stop_after
                )
                continue
            rows.append(
                TrackingRow(
                    number,
                    ORIGIN_MANUAL,
                    releases.get(number),
                    now,
                    schedule.next_search_at,
                    stop_after=schedule.stop_after,
                )
            )
        if rows:
            await self._repo.forum_tracking_save(rows)
        logger.info("forum tracking synced", added=len(fresh), removed=len(gone), manual=len(set(manual)))

    async def _due(self, manual: Sequence[str]) -> list[TrackingRow]:
        if manual:
            rows = [await self._repo.forum_tracking_get(n) for n in dict.fromkeys(manual)]
            return [row for row in rows if row is not None]
        return await self._repo.forum_tracking_due(self._now())

    # --- 次数 ---

    async def _read_wallet(self) -> None:
        await self._pace()
        try:
            wallet = await self._gateway.fetch_wallet()
        except ItemFailed as failure:
            # 读不到次数数据: 仍按设置里的上限与帖子页上的「本版今日剩餘」控制, 只是少了一层保护.
            logger.warning("forum wallet unavailable", result=failure.category)
            self.report.fail(failure.category)
            return
        self._wallet_read = bool(wallet.boards)
        self._apply_wallet(wallet)

    def _apply_wallet(self, wallet: Wallet) -> None:
        for board_id, quota in wallet.boards.items():
            pool = quota.pool_id or board_id
            self._pool_of[board_id] = pool
            self._used[pool] = quota.used
            self._site_limit[board_id] = quota.daily_limit
            self._board_names[board_id] = quota.name
        self.report.reset_at = wallet.valid_until

    def _limit(self, board_id: str | None) -> int:
        """这个板块今天最多还能自动下载到的次数上限 (设置与站方每日上限里较小的那个)."""
        configured = self._cfg.daily_limit_per_board
        site = self._site_limit.get(board_id) if board_id else None
        return configured if site is None else min(configured, site)

    def _pool(self, board_id: str) -> str:
        return self._pool_of.get(board_id, board_id)

    def _exhausted(self, board_id: str | None) -> bool:
        limit = self._limit(board_id)
        return limit <= 0 or (board_id is not None and self._used.get(self._pool(board_id), 0) >= limit)

    def _board_usage(self) -> list[BoardUsage]:
        boards = {*self._site_limit, *self._board_names, *self._pool_of}
        usage = [
            BoardUsage(
                board_id,
                self._board_names.get(board_id, ""),
                self._site_limit.get(board_id),
                self._used.get(self._pool(board_id), 0),
            )
            for board_id in boards
        ]
        return sorted(usage, key=lambda item: (item.name, item.board_id))

    # --- 单个番号 ---

    async def _process(self, row: TrackingRow) -> None:
        now = self._now()
        number = row.number
        if (await self._repo.processing_hold_snapshot()).holds(number):  # (fork) 处理到这一部之前再查
            self.report.held += 1
            return
        self._number_failures = 0
        try:
            outcome, found = await self._search_and_download(number)
        except ItemFailed as failure:
            self.report.fail(failure.category)
            self._consecutive += 1
            logger.warning("forum search failed", number=number, result=failure.category)
            outcome, found = RESULT_FAILED, False
            if self._consecutive >= MAX_CONSECUTIVE_FAILURES:
                await self._save_tracking(row, now, outcome, found)
                raise ForumStopped(StopReason.TOO_MANY_FAILURES) from failure
        except ForumStopped:
            raise
        except Exception as exc:  # 未预料的异常 (解析、数据库、磁盘 ...) 只让这个番号失败, 不拖垮整个任务
            category = "unexpected_error"
            self.report.fail(category)
            self._consecutive += 1
            logger.warning("forum search crashed", number=number, error_class=type(exc).__name__, exc_info=True)
            outcome, found = RESULT_FAILED, False
            if self._consecutive >= MAX_CONSECUTIVE_FAILURES:
                await self._save_tracking(row, now, outcome, found)
                raise ForumStopped(StopReason.TOO_MANY_FAILURES) from exc
        else:
            if not self._number_failures:
                self._consecutive = 0
        await self._save_tracking(row, now, outcome, found)
        if found:
            self.report.found_numbers.append(number)

    async def _save_tracking(self, row: TrackingRow, now: datetime, outcome: str, found: bool) -> None:
        """只写排期字段 (下次搜索 / 最近搜索 / 找到 / 结果). 任务运行期间用户可能取消 / 重新加入 / 改了来源: 来源与别的字段不写回, 行没了不重建."""
        retry_tomorrow = outcome in {RESULT_QUOTA_SKIPPED, RESULT_FAILED}
        next_at = next_after_search(now, row.stop_after, found=found, quota_skipped=retry_tomorrow)
        await self._repo.forum_tracking_update(
            row.number, next_search_at=next_at, last_searched_at=now, found=found, last_result=outcome
        )

    async def _search_and_download(self, number: str) -> tuple[str, bool]:
        await self._pace()
        hits = await self._gateway.search(number)
        self.report.searched += 1
        candidates = subtitle_first([hit for hit in hits if title_matches_number(hit.title, number)])
        self.report.candidates += len(candidates)
        logger.info("forum searched", number=number, hits=len(hits), candidates=len(candidates))
        if not candidates:
            return RESULT_NO_CANDIDATES, False
        skipped = False
        failed = False
        unknown_only = True  # 失败的候选全是 quota_unknown (判断不了是否免费): 每周重试, 不每天
        for hit in candidates:
            existing = await self._repo.forum_resource_get(hit.resource_id)
            if existing is not None and existing.downloaded_at is not None:
                continue  # 每个候选帖只下载一次
            try:
                outcome = await self._download(number, hit)
            except ItemFailed as failure:
                self.report.fail(failure.category)
                failed = True
                unknown_only = unknown_only and failure.category == "quota_unknown"
                self._number_failures += 1
                self._consecutive += 1
                logger.warning(
                    "forum download failed", number=number, resource=hit.resource_id, result=failure.category
                )
                await self._repo.forum_resource_save(
                    ResourceRow(
                        hit.resource_id, number, hit.board_id, hit.board_name, hit.title, last_error=failure.category
                    )
                )
                if self._consecutive >= MAX_CONSECUTIVE_FAILURES:
                    raise ForumStopped(StopReason.TOO_MANY_FAILURES) from failure
                continue
            self._consecutive = 0
            skipped = skipped or not outcome
        facts = (await self._repo.forum_link_facts([number])).get(number_key(number), [])
        if facts:
            if links_meet_target(facts, self._cfg):
                return RESULT_FOUND, True
            if not skipped:
                return RESULT_BELOW_TARGET, False  # 有链接但画质 / 字幕没达到目标: 继续每周搜到截止
        if skipped:
            return RESULT_QUOTA_SKIPPED, False
        if failed and unknown_only:
            return RESULT_NO_LINKS, False
        return (RESULT_FAILED if failed else RESULT_NO_LINKS), False

    async def _download(self, number: str, hit: SearchHit) -> bool:
        """下载一个候选帖并入库; 返回是否真的下载了 (``False`` = 板块次数用完, 留到明天)."""
        board_id = hit.board_id
        if board_id and self._exhausted(board_id):  # 板块次数用完就不打开页面 (正文帖也推迟到明天)
            self.report.skipped_quota += 1
            await self._remember_skipped(number, hit)
            return False
        if (await self._repo.processing_hold_snapshot()).holds(number):  # (fork) 下载前紧挨着再查
            return False
        dest = self._data_dir / DOWNLOADS_DIR / safe_dir_name(number) / safe_dir_name(hit.resource_id)

        def allow(page: ResourcePage) -> bool:
            board = board_id or page.board_id
            if page.remaining is not None and page.remaining <= 0:
                if board:
                    pool = self._pool(board)
                    self._used[pool] = max(self._used.get(pool, 0), self._limit(board))
                return False
            return not self._exhausted(board)

        await self._pace()
        downloaded = await self._gateway.download(hit.resource_id, dest, allow=allow)
        if downloaded.body_text is not None:
            await self._ingest_body(
                number, hit, downloaded.page, downloaded.body_text
            )  # 链接在正文: 没点下载, 不占次数
            return True
        if downloaded.rejected == "paid_attachment" and not self._wallet_read:
            logger.warning("forum paid verdict downgraded: wallet unread", resource=hit.resource_id)
            raise ItemFailed("quota_unknown")  # 会员页没读到板块 (会员可能到期, 免费板块也会显示点数价): 不记付费终态
        if downloaded.rejected == "no_permission":
            self.report.skipped_no_permission += 1  # 不是错误, 也不计入连续失败; 不记 downloaded_at, 下周再看
            await self._repo.forum_resource_save(
                ResourceRow(
                    hit.resource_id,
                    number_key(number),
                    hit.board_id or downloaded.page.board_id,
                    hit.board_name or downloaded.page.board_name,
                    hit.title,
                    last_error="no_permission",
                )
            )
            logger.warning("forum attachment no permission", number=number, resource=hit.resource_id)
            return True
        if downloaded.rejected is not None:
            await self._reject(number, hit, downloaded)
            return True
        if downloaded.path is None:
            if downloaded.page.remaining == 0:  # 页面上写着剩余 0: 这个次数池记成已用满
                page_board = board_id or downloaded.page.board_id
                if page_board:
                    pool = self._pool(page_board)
                    self._used[pool] = max(self._used.get(pool, 0), self._limit(page_board))
            self.report.skipped_quota += 1
            await self._remember_skipped(number, hit)
            return False
        board = board_id or downloaded.page.board_id
        if board:
            pool = self._pool(board)
            self._used[pool] = self._used.get(pool, 0) + 1
            self._board_names.setdefault(board, hit.board_name or downloaded.page.board_name or "")
        self.report.downloaded += 1
        await self._ingest(number, hit, downloaded.page, downloaded.path)
        return True

    async def _reject(self, number: str, hit: SearchHit, downloaded: Downloaded) -> None:
        """附件被拒收 (如超过大小上限): 终态. 记 ``downloaded_at`` 与原因, 以后不再下载; 已点下载的计入次数."""
        board = hit.board_id or downloaded.page.board_id
        if downloaded.charged and board:
            pool = self._pool(board)
            self._used[pool] = self._used.get(pool, 0) + 1
        if downloaded.rejected == "paid_attachment":
            self.report.skipped_paid += 1  # 不是错误 (也不计入连续失败): 站点正常, 只是这个附件要花点数
        else:
            self.report.fail(downloaded.rejected or "rejected")
        await self._repo.forum_resource_save(
            ResourceRow(
                hit.resource_id,
                number_key(number),
                hit.board_id or downloaded.page.board_id,
                hit.board_name or downloaded.page.board_name,
                hit.title,
                downloaded_at=self._now(),
                last_error=downloaded.rejected,
            )
        )
        logger.warning("forum attachment refused", number=number, resource=hit.resource_id, reason=downloaded.rejected)

    async def _remember_skipped(self, number: str, hit: SearchHit) -> None:
        await self._repo.forum_resource_save(
            ResourceRow(
                hit.resource_id, number, hit.board_id, hit.board_name, hit.title, last_error=RESULT_QUOTA_SKIPPED
            )
        )

    async def _ingest_body(self, number: str, hit: SearchHit, page: ResourcePage, text: str) -> None:
        """没有附件区、链接写在第一楼正文里: 直接从正文文字抽链接入库 (没有下载物)."""
        key = number_key(number)
        found, password = extract_text(text)
        links = [
            LinkRow(key, hit.resource_id, link.source.value, link.value, link.extract_code, password) for link in found
        ]
        added = await self._repo.forum_links_add(links)
        self.report.links += added
        await self._repo.forum_resource_save(
            ResourceRow(
                hit.resource_id,
                key,
                hit.board_id or page.board_id,
                hit.board_name or page.board_name,
                hit.title,
                downloaded_at=self._now(),
            )
        )
        logger.info("forum body links ingested", number=key, resource=hit.resource_id, links=len(links), new=added)

    async def _ingest(self, number: str, hit: SearchHit, page: ResourcePage, path: Path) -> None:
        """读下载物 (限大小)、抽链接、存二维码图片, 全部入库. 下载物解析失败不算帖子失败: 文件已下载, 记下原因."""
        key = number_key(number)
        relative = relative_path(path, self._data_dir)
        error: str | None = None
        links: list[LinkRow] = []
        try:
            if path.stat().st_size > MAX_ATTACHMENT_BYTES:
                raise ArchiveRejected("too_large")
            extraction = extract_attachment(path.name, path.read_bytes())
            links = await store_extraction(
                extraction, number_key=key, resource_id=hit.resource_id, dest_dir=path.parent, data_dir=self._data_dir
            )
        except ArchiveRejected as rejected:
            error = rejected.reason if rejected.reason == "torrent_unparsable" else f"archive_{rejected.reason}"
            logger.warning("forum attachment rejected", number=key, resource=hit.resource_id, reason=rejected.reason)
        except OSError as exc:
            error = "read_failed"
            logger.warning(
                "forum attachment unreadable", number=key, resource=hit.resource_id, error=type(exc).__name__
            )
        except Exception as exc:  # 下载物不可信, 解析出任何意外都只记原因: 下载 (和扣掉的次数) 已经发生, 不能因此不记 downloaded_at 而明天又来一遍
            error = "archive_error"
            logger.warning(
                "forum attachment crashed", number=key, resource=hit.resource_id, error_class=type(exc).__name__
            )
        if error is not None:
            self.report.fail(error)
        added = await self._repo.forum_links_add(links)
        self.report.links += added
        await self._repo.forum_resource_save(
            ResourceRow(
                hit.resource_id,
                key,
                hit.board_id or page.board_id,
                hit.board_name or page.board_name,
                hit.title,
                downloaded_at=self._now(),
                download_file=relative,
                last_error=error,
            )
        )
        logger.info("forum resource ingested", number=key, resource=hit.resource_id, links=len(links), new=added)
        if error is None:
            try:  # 入库之后才写标记 (写失败不能让入库失败)
                await asyncio.to_thread((path.parent / MARKER_NAME).write_text, "1", "utf-8")
            except OSError as exc:
                logger.warning("forum reprocessed marker not written", error=type(exc).__name__)
