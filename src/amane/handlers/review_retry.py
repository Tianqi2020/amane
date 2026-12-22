"""审核页的「重试」: 不重新请求来源站, 把待审条目按现行规则重新核对一次.

(fork, 2026-12-19) 旧 NFO 不是可信来源 (用户 12-15 / 12-19): 字段审核里「旧 NFO 与网上不一致」的待审行不再有大模型 / 规则可判, 也不再产生新的;
这类旧行的重试 = 提交一次不联网的缓存重刮 (只重算文本字段与图片, 复用各站快照与译文缓存): 取值按网上来源重新算 (旧 NFO 只在网上完全没有值时兜底),
写库时旧判定行按新规则结案 (``replace_nfo_reviews``). 聚合规则转人工的待审行 (发售日单一来源、版次待定、男演员待审、补认第一部待审) 不是旧 NFO 判的, 不在这里重试, 记为跳过.
身份审核同理: 旧 NFO 不是可信来源, 重试 = 对该文件提交不读旧 NFO 的缓存重刮, 由刮削路径按站与站之间的核对和文件片长重新得出结论.

约定 (接口见 ``api/routes/nfo_reviews.py``):
- 只处理仍待审的条目; 人工处理过的与已被重刮替换的不动. 同一条目已在重试中时不重复提交;
- 单元 (一部片的字段待审 / 一条身份审核) 不超过 1 个同步执行, 更多放后台协程, 进度按条目计数, 可取消.
"""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field

import structlog

from ..db.models import (
    RULE_REASON_PREFIX,
    IdentityReview,
    NfoFieldReview,
    TaskGroupKind,
)
from ..db.repository import Repository
from ..enums import NfoRetryItemKind, NfoRetryOutcome
from ..parsing import ContentType
from .models import CacheKind, ScrapePart, ScrapePayload

logger = structlog.get_logger()

DEFAULT_CONCURRENCY = 4
"""后台同时在问的单元数上限; 裁决器自身还有限速与并发上限 (API 方式限速, Claude Code 方式限并发)."""


class AdjudicatorUnavailable(Exception):
    """大模型裁决未启用, 或缺少可用的密钥 / 命令."""


@dataclass(frozen=True)
class RetryItemResult:
    kind: NfoRetryItemKind
    id: int
    outcome: NfoRetryOutcome


@dataclass
class RetryProgress:
    """后台批量的累计进度, 按条目计数 (字段冲突与身份审核各算一条)."""

    total: int = 0
    done: int = 0
    decided: int = 0
    pending: int = 0
    rescrape: int = 0
    skipped: int = 0
    failed: int = 0
    organize_queued: int = 0
    running: bool = False


@dataclass(frozen=True)
class RetrySubmission:
    accepted_fields: int
    accepted_identities: int
    skipped_not_pending: int
    """给出了 id 但已不是待审 (人工处理过、已被重刮替换或不存在)."""
    skipped_in_flight: int
    """已在重试中, 不重复提交."""
    background: bool
    results: list[RetryItemResult]
    """同步执行时的逐条结果; 后台执行时为空, 进度见 ``ReviewRetryService.progress``."""
    rescrape_task_ids: list[int]
    organize_task_ids: list[int]


@dataclass
class _Sink:
    """一次提交里各单元产生的后继任务."""

    rescrape: list[int] = field(default_factory=list)
    organize: list[int] = field(default_factory=list)
    organized_media: set[int] = field(default_factory=set)
    group_id: int | None = None
    """本次提交的请求分组 (首次需要入队后继时才建, 没有后继不留空组)."""
    group_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    counted_organize: int = 0
    """已计入批量进度的整理任务数."""
    automatic: bool = False
    """True = 冷却结束后的自动重裁 (``cooldown_retry``): 决定不排整理 (整理只由用户本人发起); 仍请求失败时把旧的失败理由换成新的."""


@dataclass
class _Unit:
    kind: NfoRetryItemKind
    ids: list[int]
    run: Callable[[list[RetryItemResult]], Awaitable[list[RetryItemResult]]]
    done: list[RetryItemResult] = field(default_factory=list)
    """已经落库 (或已有定论) 的条目; 取消时据此区分「已做完」与「没做」."""

    def results(self, outcome: NfoRetryOutcome) -> list[RetryItemResult]:
        return [RetryItemResult(self.kind, i, outcome) for i in self.ids]

    def unfinished(self, outcome: NfoRetryOutcome) -> list[RetryItemResult]:
        finished = {r.id for r in self.done}
        return [*self.done, *(RetryItemResult(self.kind, i, outcome) for i in self.ids if i not in finished)]


def is_rule_review(review: NfoFieldReview) -> bool:
    """聚合规则直接转人工的待审行 (发售日单一来源、版次待定、男演员待审): 不是旧 NFO 判的, 重试 / 重审都不碰."""
    return review.reason.startswith(RULE_REASON_PREFIX) and any(
        tag in review.reason for tag in ("发售日单一来源", "版次待定", "男演员待审", "补认第一部待审")
    )


class ReviewRetryService:
    def __init__(self, repo: Repository, *, concurrency: int = DEFAULT_CONCURRENCY) -> None:
        self._repo = repo
        self._semaphore = asyncio.Semaphore(concurrency)
        self._busy_fields: set[int] = set()
        self._busy_identities: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._progress = RetryProgress()
        self._stopped = False

    @property
    def progress(self) -> RetryProgress:
        self._progress.running = bool(self._tasks)
        return self._progress

    @property
    def busy_field_ids(self) -> list[int]:
        return sorted(self._busy_fields)

    @property
    def busy_identity_ids(self) -> list[int]:
        return sorted(self._busy_identities)

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def cancel(self) -> None:
        """停止后台批量: 已完成的保留, 没做完的不再继续 (其条目记为跳过)."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def aclose(self) -> None:
        await self.cancel()

    async def submit(
        self,
        *,
        field_review_ids: Collection[int] = (),
        identity_review_ids: Collection[int] = (),
        all_pending: bool = False,
        kind: NfoRetryItemKind | None = None,
        automatic: bool = False,
    ) -> RetrySubmission:
        """挑出仍待审且不在重试中的条目并执行; 单元不超过 1 个时同步执行, 否则放后台."""
        want_fields = set(field_review_ids)
        want_identities = set(identity_review_ids)
        fields: list[NfoFieldReview] = []
        identities: list[IdentityReview] = []
        if all_pending:
            # kind 限定只取其中一类 (审核页两个标签各自的「重试全部待审」).
            if kind is not NfoRetryItemKind.IDENTITY:
                fields = await self._repo.list_pending_nfo_reviews()
            if kind is not NfoRetryItemKind.FIELD:
                identities = await self._repo.list_pending_identity_reviews()
            not_pending = 0
        else:
            if want_fields:
                fields = await self._repo.list_pending_nfo_reviews(want_fields)
            if want_identities:
                identities = await self._repo.list_pending_identity_reviews(want_identities)
            not_pending = len(want_fields) - len(fields) + len(want_identities) - len(identities)

        # (fork) 暂停处理影片的审核不重试 (不问大模型、不重刮)
        on_hold = await self._repo.held_metadata_ids([r.metadata_id for r in (*fields, *identities)])
        fields = [r for r in fields if r.metadata_id not in on_hold]
        identities = [r for r in identities if r.metadata_id not in on_hold]

        # 认领与排重之间不跨 await, 并发提交同一条目只会有一方认领到.
        in_flight = 0
        claimed_fields: list[NfoFieldReview] = []
        for review in fields:
            assert review.id is not None
            if review.id in self._busy_fields:
                in_flight += 1
            else:
                self._busy_fields.add(review.id)
                claimed_fields.append(review)
        claimed_identities: list[IdentityReview] = []
        for ireview in identities:
            assert ireview.id is not None
            if ireview.id in self._busy_identities:
                in_flight += 1
            else:
                self._busy_identities.add(ireview.id)
                claimed_identities.append(ireview)

        by_metadata: dict[int, list[NfoFieldReview]] = {}
        for review in claimed_fields:
            by_metadata.setdefault(review.metadata_id, []).append(review)

        sink = _Sink(automatic=automatic)
        units: list[_Unit] = [self._field_unit(metadata_id, group, sink) for metadata_id, group in by_metadata.items()]
        units.extend(self._identity_unit(ireview, sink) for ireview in claimed_identities)

        def submission(*, background: bool, results: list[RetryItemResult]) -> RetrySubmission:
            return RetrySubmission(
                accepted_fields=len(claimed_fields),
                accepted_identities=len(claimed_identities),
                skipped_not_pending=not_pending,
                skipped_in_flight=in_flight,
                background=background,
                results=results,
                rescrape_task_ids=sink.rescrape,
                organize_task_ids=sink.organize,
            )

        if len(units) <= 1:
            results: list[RetryItemResult] = []
            for unit in units:
                results.extend(await self._execute(unit, sink, limited=False))
            return submission(background=False, results=results)

        if not self._tasks:
            self._progress = RetryProgress()
            self._stopped = False
        self._progress.total += sum(len(unit.ids) for unit in units)
        # 还没开始执行的单元: 批量在它们开始前就被取消时, 协程不会运行, finally 释放不了忙碌标记.
        unstarted = {id(unit): unit for unit in units}
        task = asyncio.create_task(self._run_batch(units, sink, unstarted))
        self._tasks.add(task)
        # 先结算没开始的单元, 再移出任务集合: cancel() / 状态查询看到的总是结算后的进度.
        task.add_done_callback(lambda _: self._settle_unstarted(unstarted))
        task.add_done_callback(self._tasks.discard)
        return submission(background=True, results=[])

    async def _run_batch(self, units: Sequence[_Unit], sink: _Sink, unstarted: dict[int, _Unit]) -> None:
        # return_exceptions=True: 批量被取消时 gather 要等所有单元都收尾. 缺省 (False) 下第一个被取消的单元一结束,
        # gather 就立刻抛出 CancelledError, 批量任务随之结束 (running=False), 其余单元的 finally 还没跑,
        # 忙碌标记会短暂残留 (Q96 复发). 单元的异常已在 _execute / _run_unit 里转成结果, 不会丢.
        await asyncio.gather(
            *(self._execute(unit, sink, limited=True, unstarted=unstarted) for unit in units),
            return_exceptions=True,
        )

    def _settle_unstarted(self, unstarted: dict[int, _Unit]) -> None:
        """批量结束时仍没开始的单元 (开始前就被取消): 释放忙碌标记, 条目记为跳过."""
        for unit in unstarted.values():
            self._release(unit)
            self._account(unit, unit.results(NfoRetryOutcome.SKIPPED))
        unstarted.clear()

    def _release(self, unit: _Unit) -> None:
        busy = self._busy_fields if unit.kind is NfoRetryItemKind.FIELD else self._busy_identities
        busy.difference_update(unit.ids)

    def _account(self, unit: _Unit, results: Sequence[RetryItemResult]) -> None:
        p = self._progress
        for item in results:
            match item.outcome:
                case NfoRetryOutcome.DECIDED:
                    p.decided += 1
                case NfoRetryOutcome.PENDING:
                    p.pending += 1
                case NfoRetryOutcome.RESCRAPE:
                    p.rescrape += 1
                case NfoRetryOutcome.SKIPPED:
                    p.skipped += 1
                case NfoRetryOutcome.FAILED:
                    p.failed += 1
        p.done += len(unit.ids)

    async def _execute(
        self, unit: _Unit, sink: _Sink, *, limited: bool, unstarted: dict[int, _Unit] | None = None
    ) -> list[RetryItemResult]:
        """执行一个单元: 开始前重新取裁决器 (配置变更后可能已不可用), 异常转成失败结果, 总是释放忙碌标记."""
        if unstarted is not None:
            unstarted.pop(id(unit), None)
        results = unit.results(NfoRetryOutcome.SKIPPED)
        try:
            if limited:
                async with self._semaphore:
                    results = await self._run_unit(unit)
            else:
                results = await self._run_unit(unit)
        except asyncio.CancelledError:
            if limited:
                # 取消时已落库的条目照实计入, 没做的才算跳过.
                self._account(unit, unit.unfinished(NfoRetryOutcome.SKIPPED))
                self._count_organize(sink)
            raise
        finally:
            self._release(unit)
        if limited:
            self._account(unit, results)
            self._count_organize(sink)
        return results

    def _count_organize(self, sink: _Sink) -> None:
        self._progress.organize_queued += len(sink.organize) - sink.counted_organize
        sink.counted_organize = len(sink.organize)

    async def _run_unit(self, unit: _Unit) -> list[RetryItemResult]:
        if self._stopped:
            return unit.results(NfoRetryOutcome.SKIPPED)
        try:
            return await unit.run(unit.done)
        except Exception:
            logger.exception("review retry unit failed", kind=str(unit.kind), ids=unit.ids)
            return unit.results(NfoRetryOutcome.FAILED)

    def _field_unit(self, metadata_id: int, reviews: list[NfoFieldReview], sink: _Sink) -> _Unit:
        ids = [r.id for r in reviews if r.id is not None]

        async def run(done: list[RetryItemResult]) -> list[RetryItemResult]:
            return await self._retry_fields(metadata_id, reviews, sink, done)

        return _Unit(NfoRetryItemKind.FIELD, ids, run)

    def _identity_unit(self, review: IdentityReview, sink: _Sink) -> _Unit:
        assert review.id is not None

        async def run(done: list[RetryItemResult]) -> list[RetryItemResult]:
            return [await self._retry_identity(review, sink, done)]

        return _Unit(NfoRetryItemKind.IDENTITY, [review.id], run)

    async def _retry_fields(
        self, metadata_id: int, reviews: list[NfoFieldReview], sink: _Sink, results: list[RetryItemResult]
    ) -> list[RetryItemResult]:
        """字段待审的重试: 旧 NFO 导入留下的行 = 提交一次不联网的缓存重刮 (取值按网上重算, 写库时旧行结案); 聚合规则转人工的行不碰 (记跳过)."""

        def items(rows: Sequence[NfoFieldReview], outcome: NfoRetryOutcome) -> list[RetryItemResult]:
            return [RetryItemResult(NfoRetryItemKind.FIELD, r.id, outcome) for r in rows if r.id is not None]

        meta = await self._repo.get_metadata(metadata_id)
        legacy_rows = [r for r in reviews if not is_rule_review(r)]
        results.extend(items([r for r in reviews if is_rule_review(r)], NfoRetryOutcome.SKIPPED))
        if meta is None or not legacy_rows:
            results.extend(items(legacy_rows, NfoRetryOutcome.SKIPPED))
            return results
        media = await self._repo.get_media_by_metadata_id(metadata_id)
        media_id = next((m.id for m in media if m.id is not None), None)
        task_id = await self._submit_rescrape(meta.number, meta.content_type, media_id, sink, variant=meta.variant)
        if task_id is not None:
            sink.rescrape.append(task_id)
        logger.info(
            "field review retry: rescrape without legacy nfo judgement",
            metadata_id=metadata_id,
            fields=[str(r.field) for r in legacy_rows],
        )
        results.extend(items(legacy_rows, NfoRetryOutcome.RESCRAPE))
        return results

    async def _retry_identity(
        self, review: IdentityReview, sink: _Sink, done: list[RetryItemResult]
    ) -> RetryItemResult:
        """(fork, A1) 身份审核的重试 = 按当前规则重新核对: 提交一次不联网的重刮 (用缓存重算), 由刮削路径按站与站之间的核对和文件片长重新得出结论.

        旧 NFO 不是可信来源 (用户 2026-12-19): 不再用旧 NFO 与网上的比对问大模型「是不是这部」, 也不再按旧 NFO 窄化站点重刮,
        重刮也不读旧 NFO (``legacy_nfo`` 不带)."""
        assert review.id is not None
        meta = await self._repo.get_metadata(review.metadata_id)
        media = await self._repo.get_media_file(review.media_file_id)
        if meta is None or media is None or media.id is None:
            return RetryItemResult(NfoRetryItemKind.IDENTITY, review.id, NfoRetryOutcome.SKIPPED)
        task_id = await self._submit_rescrape(meta.number, meta.content_type, media.id, sink)
        if task_id is not None:
            sink.rescrape.append(task_id)
        logger.info("identity review retry: rescrape without legacy nfo", review_id=review.id, number=meta.number)
        return RetryItemResult(NfoRetryItemKind.IDENTITY, review.id, NfoRetryOutcome.RESCRAPE)

    async def _group_for(self, sink: _Sink) -> int | None:
        """一次重试提交 = 一个 READJUDICATE 分组 (重试派生的重刮 / 整理都归它), 首次用到时才建."""
        async with sink.group_lock:
            if sink.group_id is None:
                group = await self._repo.create_task_group(TaskGroupKind.READJUDICATE, "", {"source": "review_retry"})
                sink.group_id = group.id
            return sink.group_id

    async def _submit_rescrape(
        self, number: str, content_type: ContentType, media_file_id: int | None, sink: _Sink, *, variant: str = ""
    ) -> int | None:
        created = await self._repo.submit_scrape_tasks(
            [
                ScrapePayload(
                    number=number,
                    content_type=content_type,
                    media_file_id=media_file_id,
                    use_cache={CacheKind.metadata, CacheKind.trans},
                    variant="" if media_file_id is not None else variant,
                    no_organize=sink.automatic,  # 自动重裁的重刮刮完也不链整理; 手动重试维持原样 (PR 249)
                    parts={
                        ScrapePart.metadata,
                        ScrapePart.images,
                    },  # (fork) 重试按快照重判文本并重选图片, 不为它请求来源站
                )
            ],
            group_id=await self._group_for(sink),
        )
        return created[0][0].id if created else None
