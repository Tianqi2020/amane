"""重审的预估与执行 (类别无关的部分)."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from ...parsing import ContentType
from .protocol import (
    WRITING_OUTCOMES,
    RejudgeContext,
    RejudgeKind,
    RejudgeOutcome,
    Rejudger,
    RejudgeScope,
    RejudgeVerdict,
)

if TYPE_CHECKING:
    from ...db.repository import Repository

logger = structlog.get_logger()

SAMPLES_PER_OUTCOME = 20
"""预估里每种结果最多带的样例条数."""


@dataclass(frozen=True)
class RejudgeSample:
    row_id: int
    subject: str
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RejudgePreview:
    kind: RejudgeKind
    total: int
    counts: dict[str, int]
    samples: dict[str, list[RejudgeSample]]
    token: str
    reasons: dict[str, int] = field(default_factory=dict)
    """各结果下按理由归类的计数 (理由原文的前缀), 方便看大头."""


def preview_token(verdicts: Sequence[RejudgeVerdict]) -> str:
    """候选摘要: 行、判定结果与行版本; 执行时重算它与预估时的比对, 不一致说明预估已过期."""
    text = "\n".join(f"{v.row_id}:{v.outcome}:{v.snapshot}" for v in sorted(verdicts, key=lambda v: v.row_id))
    return hashlib.sha256(text.encode()).hexdigest()[:20]


async def judge_scope(rejudger: Rejudger, scope: RejudgeScope) -> list[RejudgeVerdict]:
    ids = await rejudger.candidates(scope)
    return await rejudger.judge_all(ids)


def build_preview(
    kind: RejudgeKind, verdicts: Sequence[RejudgeVerdict], *, samples_per: int = SAMPLES_PER_OUTCOME
) -> RejudgePreview:
    counts: Counter[str] = Counter({outcome.value: 0 for outcome in RejudgeOutcome})
    samples: dict[str, list[RejudgeSample]] = {}
    reasons: Counter[str] = Counter()
    for v in verdicts:
        counts[v.outcome.value] += 1
        reasons[f"{v.outcome.value}|{v.reason.split(':')[0][:40]}"] += 1
        bucket = samples.setdefault(v.outcome.value, [])
        if len(bucket) < samples_per:
            bucket.append(RejudgeSample(v.row_id, v.subject, v.reason, dict(v.detail)))
    return RejudgePreview(
        kind=kind,
        total=len(verdicts),
        counts=dict(counts),
        samples=samples,
        token=preview_token(verdicts),
        reasons=dict(reasons.most_common(30)),
    )


async def preview(rejudger: Rejudger, scope: RejudgeScope) -> RejudgePreview:
    """只读预估: 不写库."""
    return build_preview(rejudger.kind, await judge_scope(rejudger, scope))


@dataclass
class RejudgeRunResult:
    counts: dict[str, int] = field(default_factory=dict)
    """判定的各结果计数 (含没写库的)."""
    applied: dict[str, int] = field(default_factory=dict)
    """真写库的各结果计数."""
    skipped_changed: int = 0
    """判定到落库之间行已被改动而跳过的条数."""
    log_ids: list[int] = field(default_factory=list)
    follow_up_task_ids: list[int] = field(default_factory=list)
    rescrape_metadata_ids: list[int] = field(default_factory=list)


async def rescrape_payload_for(repo: Repository, metadata_id: int) -> Any | None:
    """带缓存重刮这部 (只用库里已有快照与译文缓存, 缺的站会联网; 不整理). 影片不存在返回 None."""
    from ...handlers.models import CacheKind, ScrapePayload

    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        return None
    files = [m for m in await repo.get_media_by_metadata_id(metadata_id) if m.id is not None]
    legacy = bool(files) and "local_nfo" in (meta.raw or {})
    content_type: ContentType = meta.content_type
    return ScrapePayload(
        number=meta.number,
        content_type=content_type,
        media_file_id=files[0].id if files else None,
        use_cache={CacheKind.metadata, CacheKind.trans},
        legacy_nfo=legacy,
        variant="" if files else meta.variant,
        no_organize=True,
    )


async def run(
    rejudger: Rejudger,
    ctx: RejudgeContext,
    scope: RejudgeScope,
    *,
    rescrape_needed: bool = False,
    on_progress: Callable[[int, int, str], Awaitable[None]] | None = None,
    expect_token: str | None = None,
) -> RejudgeRunResult:
    """执行: 逐行重判再落库 (落库在写锁内核对行版本, 变了的跳过). 绝不调整理 / NFO 同步.

    ``expect_token`` 给出时先整体判一遍核对摘要 (用户确认的预估), 不一致抛 ``ValueError`` 不写任何东西.
    """
    verdicts = await judge_scope(rejudger, scope)
    if expect_token is not None and preview_token(verdicts) != expect_token:
        raise ValueError("预估已过期")
    result = RejudgeRunResult()
    counter: Counter[str] = Counter()
    applied: Counter[str] = Counter()
    rescrape_ids: list[int] = []
    total = len(verdicts)
    for index, verdict in enumerate(verdicts, start=1):
        counter[verdict.outcome.value] += 1
        if verdict.outcome in WRITING_OUTCOMES:
            outcome = await rejudger.apply(verdict, ctx)
            if outcome.applied:
                applied[verdict.outcome.value] += 1
                result.log_ids.extend(outcome.log_ids)
            else:
                result.skipped_changed += 1
        elif verdict.outcome is RejudgeOutcome.NEEDS_RESCRAPE and verdict.metadata_id is not None:
            rescrape_ids.append(verdict.metadata_id)
        if on_progress is not None and (index % 20 == 0 or index == total):
            await on_progress(index, total, f"已判 {index}/{total}")
    result.counts = dict(counter)
    result.applied = dict(applied)
    if rescrape_needed and rescrape_ids:
        result.rescrape_metadata_ids = list(dict.fromkeys(rescrape_ids))
        payloads = []
        for metadata_id in result.rescrape_metadata_ids:
            payload = await rescrape_payload_for(ctx.repo, metadata_id)
            if payload is not None:
                payloads.append(payload)
        if payloads:
            created = await ctx.repo.submit_scrape_tasks(payloads)
            result.follow_up_task_ids = [task.id for task, _ in created if task.id is not None]
    return result
