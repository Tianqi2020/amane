"""审核页的「重试」: 不重刮, 直接把待审条目再交给大模型判定一次.

字段冲突用判定记录里存的 NFO 值 / 网上值 / 各站原值重建 ``FieldComparison``, 一部片一次请求, 结果交给
``apply_import`` 按刮削时同一套规则定状态 (把握度不低于门槛才采用, 否则仍待审). 身份审核用存下的差异摘要重建
``IdentityQuestion`` 直接重问, 结果经 ``judge_identity`` 与 ``record_identity`` 落库; 存的数据不足以重建时,
改为对该文件提交带旧 NFO 的刮削 (复用各站快照与译文缓存), 由刮削路径重新裁决.

只处理仍待审的条目; 人工处理过的与已被重刮替换的不动. 同一条目已在重试中时不重复提交.
"""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

import structlog

from ..aggregate.models import AggregatedMetadata
from ..aggregate.reconcile import DifferenceAssessment, DifferenceReason, FieldComparison, FieldValue, Verdict
from ..db.models import IdentityReview, IdentityReviewStatus, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from ..db.repo_types import WriteMode
from ..enums import MetadataField
from ..llm.adjudicator import ConflictAdjudicator, IdentityAdjudicator, IdentityQuestion
from ..parsing import ContentType
from .identity import record_identity
from .legacy_nfo import apply_import, chosen_value, judge_identity, metadata_update
from .models import CacheKind, ScrapePayload

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

DEFAULT_CONCURRENCY = 4
"""同时在问的部数上限; 裁决器自身还有限速与并发上限 (API 方式限速, Claude Code 方式限并发)."""


class AdjudicatorUnavailable(Exception):
    """大模型裁决未启用, 或缺少可用的密钥 / 命令."""


class RetryKind(StrEnum):
    FIELD = "field"
    IDENTITY = "identity"


class RetryOutcome(StrEnum):
    DECIDED = "decided"
    """字段: 把握度够, 已采用并改为大模型判定; 身份: 判定是同一部且把握够, 待审已清掉."""
    PENDING = "pending"
    """仍待人工: 大模型没有把握 / 请求失败 / 答复无法解析, 记录已按这次的答复更新."""
    RESCRAPE = "rescrape"
    """存的数据不足以重建问题, 已改为提交刮削."""
    SKIPPED = "skipped"
    """提交后到执行前, 该条已不再待审或所属影片 / 文件已不存在."""


@dataclass(frozen=True)
class RetryItemResult:
    kind: RetryKind
    id: int
    outcome: RetryOutcome


@dataclass
class RetryProgress:
    total: int = 0
    """本轮累计提交的单元数 (一部片的字段冲突算一个, 每条身份审核算一个)."""
    done: int = 0
    decided: int = 0
    pending: int = 0
    rescrape: int = 0
    skipped: int = 0
    failed: int = 0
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


def comparison_from_review(review: NfoFieldReview) -> FieldComparison:
    """用存下的两边取值与各站原值重建刮削时交给大模型的冲突比对."""
    return FieldComparison(
        field=review.field,
        verdict=Verdict.CONFLICT,
        nfo=review.nfo_value,
        online=review.online_value,
        evidence=dict(review.evidence),
    )


def identity_inputs(review: IdentityReview) -> tuple[DifferenceAssessment, list[FieldComparison]] | None:
    """从身份审核存下的差异摘要重建判定输入; 数据不足 (没有差别规则或差异) 时返回 None."""
    try:
        reasons = tuple(DifferenceReason(r) for r in review.difference_reasons)
        comparisons = [
            FieldComparison(
                field=MetadataField(item["field"]),
                verdict=Verdict.CONFLICT,
                nfo=item.get("nfo"),
                online=item.get("online"),
            )
            for item in review.differences
        ]
    except ValueError, KeyError, TypeError:
        return None
    if not reasons or not comparisons:
        return None
    return DifferenceAssessment(reasons=reasons), comparisons


def _online_source(review: NfoFieldReview) -> str | None:
    """选网上值时的来源站点: 原值与网上值相同的第一个站点."""
    for site, value in review.evidence.items():
        if value == review.online_value:
            return site
    return next(iter(review.evidence), None)


class ReviewRetryService:
    def __init__(
        self,
        repo: Repository,
        get_adjudicator: Callable[[], ConflictAdjudicator | None],
        get_min_confidence: Callable[[], float],
        *,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        self._repo = repo
        self._get_adjudicator = get_adjudicator
        self._get_min_confidence = get_min_confidence
        self._semaphore = asyncio.Semaphore(concurrency)
        self._busy_fields: set[int] = set()
        self._busy_identities: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._progress = RetryProgress()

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

    async def submit(
        self,
        *,
        field_review_ids: Collection[int] = (),
        identity_review_ids: Collection[int] = (),
        all_pending: bool = False,
        kind: RetryKind | None = None,
    ) -> RetrySubmission:
        """挑出仍待审且不在重试中的条目并执行; 单元不超过 1 个时同步执行, 否则放后台."""
        adjudicator = self._get_adjudicator()
        if adjudicator is None:
            raise AdjudicatorUnavailable("大模型裁决未启用或不可用")

        want_fields = set(field_review_ids)
        want_identities = set(identity_review_ids)
        fields: list[NfoFieldReview] = []
        identities: list[IdentityReview] = []
        if all_pending:
            # kind 限定只取其中一类 (审核页两个标签各自的「重试全部待审」).
            if kind is not RetryKind.IDENTITY:
                fields = await self._repo.list_pending_nfo_reviews()
            if kind is not RetryKind.FIELD:
                identities = await self._repo.list_pending_identity_reviews()
            not_pending = 0
        else:
            if want_fields:
                fields = await self._repo.list_pending_nfo_reviews(want_fields)
            if want_identities:
                identities = await self._repo.list_pending_identity_reviews(want_identities)
            not_pending = len(want_fields) - len(fields) + len(want_identities) - len(identities)

        # 认领与排重之间不跨 await, 并发提交同一条目只会有一方认领到.
        in_flight = 0
        claimed_fields = []
        for review in fields:
            assert review.id is not None
            if review.id in self._busy_fields:
                in_flight += 1
            else:
                self._busy_fields.add(review.id)
                claimed_fields.append(review)
        claimed_identities = []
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

        rescrape_ids: list[int] = []
        units: list[Callable[[], Awaitable[list[RetryItemResult]]]] = []
        for metadata_id, group in by_metadata.items():
            units.append(self._field_unit(adjudicator, metadata_id, group))
        units.extend(self._identity_unit(adjudicator, ireview, rescrape_ids) for ireview in claimed_identities)

        def submission(*, background: bool, results: list[RetryItemResult]) -> RetrySubmission:
            return RetrySubmission(
                accepted_fields=len(claimed_fields),
                accepted_identities=len(claimed_identities),
                skipped_not_pending=not_pending,
                skipped_in_flight=in_flight,
                background=background,
                results=results,
                rescrape_task_ids=rescrape_ids,
            )

        if len(units) <= 1:
            results: list[RetryItemResult] = []
            for unit in units:
                results.extend(await unit())
            return submission(background=False, results=results)

        if not self._tasks:
            self._progress = RetryProgress()
        self._progress.total += len(units)
        task = asyncio.create_task(self._run_batch(units))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return submission(background=True, results=[])

    async def _run_batch(self, units: Sequence[Callable[[], Awaitable[list[RetryItemResult]]]]) -> None:
        async def one(unit: Callable[[], Awaitable[list[RetryItemResult]]]) -> None:
            async with self._semaphore:
                try:
                    results = await unit()
                except Exception:
                    logger.exception("review retry unit failed")
                    self._progress.failed += 1
                    self._progress.done += 1
                    return
            for item in results:
                match item.outcome:
                    case RetryOutcome.DECIDED:
                        self._progress.decided += 1
                    case RetryOutcome.PENDING:
                        self._progress.pending += 1
                    case RetryOutcome.RESCRAPE:
                        self._progress.rescrape += 1
                    case RetryOutcome.SKIPPED:
                        self._progress.skipped += 1
            self._progress.done += 1

        await asyncio.gather(*(one(unit) for unit in units))

    def _field_unit(
        self, adjudicator: ConflictAdjudicator, metadata_id: int, reviews: list[NfoFieldReview]
    ) -> Callable[[], Awaitable[list[RetryItemResult]]]:
        async def run() -> list[RetryItemResult]:
            try:
                return await self._retry_fields(adjudicator, metadata_id, reviews)
            finally:
                for review in reviews:
                    self._busy_fields.discard(review.id)  # type: ignore[arg-type]

        return run

    def _identity_unit(
        self, adjudicator: ConflictAdjudicator, review: IdentityReview, rescrape_ids: list[int]
    ) -> Callable[[], Awaitable[list[RetryItemResult]]]:
        async def run() -> list[RetryItemResult]:
            try:
                return [await self._retry_identity(adjudicator, review, rescrape_ids)]
            finally:
                self._busy_identities.discard(review.id)  # type: ignore[arg-type]

        return run

    async def _retry_fields(
        self, adjudicator: ConflictAdjudicator, metadata_id: int, reviews: list[NfoFieldReview]
    ) -> list[RetryItemResult]:
        def skipped(items: Sequence[NfoFieldReview]) -> list[RetryItemResult]:
            return [RetryItemResult(RetryKind.FIELD, r.id, RetryOutcome.SKIPPED) for r in items if r.id is not None]

        meta = await self._repo.get_metadata(metadata_id)
        usable = [r for r in reviews if r.nfo_value is not None and r.online_value is not None]
        if meta is None or not usable:
            return skipped(reviews)
        comparisons = [comparison_from_review(r) for r in usable]
        rulings = await adjudicator.adjudicate(meta.number, comparisons)
        # 与刮削同一套规则: apply_import 按把握度门槛定状态与选择, 值再按选择取.
        outcome = apply_import(
            AggregatedMetadata(number=meta.number), comparisons, rulings, min_confidence=self._get_min_confidence()
        )
        results = skipped([r for r in reviews if r not in usable])
        for review, new in zip(usable, outcome.reviews, strict=True):
            assert review.id is not None
            settled = await self._repo.settle_pending_nfo_review(
                review.id, status=new.status, choice=new.choice, confidence=new.confidence, reason=new.reason
            )
            if settled is None:
                results.append(RetryItemResult(RetryKind.FIELD, review.id, RetryOutcome.SKIPPED))
                continue
            if new.status is NfoReviewStatus.LLM:
                await self._write_decided(review, new)
                results.append(RetryItemResult(RetryKind.FIELD, review.id, RetryOutcome.DECIDED))
            else:
                results.append(RetryItemResult(RetryKind.FIELD, review.id, RetryOutcome.PENDING))
        logger.info(
            "nfo review retry fields",
            metadata_id=metadata_id,
            asked=len(usable),
            decided=sum(1 for r in results if r.outcome is RetryOutcome.DECIDED),
        )
        return results

    async def _write_decided(self, review: NfoFieldReview, new: NfoFieldReview) -> None:
        """采用裁决选定的值. 待审期间库里放的是 NFO 值, 选 NFO 时无需改; 字段本来就锁定着, 手动写入保持锁定."""
        if new.choice is None or new.choice is NfoReviewChoice.NFO:
            return
        assert review.nfo_value is not None and review.online_value is not None
        value: FieldValue = chosen_value(new.choice, review.nfo_value, review.online_value)
        meta = await self._repo.get_metadata(review.metadata_id)
        if meta is None:
            return
        sources = dict(meta.field_sources or {})
        if new.choice is NfoReviewChoice.ONLINE:
            site = _online_source(review)
            if site is not None:
                sources[str(review.field)] = site
        updates = metadata_update(review.field, value)
        updates["field_sources"] = sources
        await self._repo.update_metadata(review.metadata_id, mode=WriteMode.MANUAL, **updates)

    async def _retry_identity(
        self, adjudicator: ConflictAdjudicator, review: IdentityReview, rescrape_ids: list[int]
    ) -> RetryItemResult:
        assert review.id is not None
        meta = await self._repo.get_metadata(review.metadata_id)
        media = await self._repo.get_media_file(review.media_file_id)
        if meta is None or media is None or media.id is None:
            return RetryItemResult(RetryKind.IDENTITY, review.id, RetryOutcome.SKIPPED)
        inputs = identity_inputs(review)
        if inputs is None or not isinstance(adjudicator, IdentityAdjudicator):
            task_id = await self._submit_rescrape(meta.number, meta.content_type, media.id)
            if task_id is not None:
                rescrape_ids.append(task_id)
            return RetryItemResult(RetryKind.IDENTITY, review.id, RetryOutcome.RESCRAPE)
        assessment, comparisons = inputs
        question = IdentityQuestion(
            file_duration_minutes=review.file_duration / 60 if review.file_duration is not None else None,
            comparisons=comparisons,
        )
        answer = await adjudicator.adjudicate_identity(meta.number, [], question)
        finding = judge_identity(
            assessment,
            comparisons,
            answer.identity,
            file_duration=review.file_duration,
            min_confidence=self._get_min_confidence(),
        )
        current = await self._repo.get_identity_review(review.id)
        if current is None or current.status is not IdentityReviewStatus.PENDING:
            return RetryItemResult(RetryKind.IDENTITY, review.id, RetryOutcome.SKIPPED)
        await record_identity(self._repo, review.media_file_id, review.metadata_id, finding)
        return RetryItemResult(
            RetryKind.IDENTITY, review.id, RetryOutcome.DECIDED if finding is None else RetryOutcome.PENDING
        )

    async def _submit_rescrape(self, number: str, content_type: ContentType, media_file_id: int) -> int | None:
        created = await self._repo.submit_scrape_tasks(
            [
                ScrapePayload(
                    number=number,
                    content_type=content_type,
                    media_file_id=media_file_id,
                    use_cache={CacheKind.metadata, CacheKind.trans},
                    legacy_nfo=True,
                )
            ]
        )
        return created[0][0].id if created else None


__all__ = [
    "AdjudicatorUnavailable",
    "RetryItemResult",
    "RetryKind",
    "RetryOutcome",
    "RetryProgress",
    "RetrySubmission",
    "ReviewRetryService",
    "comparison_from_review",
    "identity_inputs",
]
