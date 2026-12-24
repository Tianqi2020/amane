"""重审的预估与执行 (类别无关的部分)."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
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
    rescrape_films: int = 0
    """「需重刮」涉及的影片数 (重刮按影片排, 一部片可能有多条待审行)."""
    frozen_rows: list[list[Any]] = field(default_factory=list)  # (fork) 冻结范围: [行 id, 行版本, 判定结果]
    preview_id: int | None = None  # (fork) 冻结范围存库后的编号, 由调用方 (路由 / 任务) 写入


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def digest_token(rows: Sequence[tuple[int, str]]) -> str:
    """待审行摘要: 行 id 与行版本 (不含判定结果). 执行接口只核对它, 不重新判定."""
    return _sha("\n".join(f"{i}:{snap}" for i, snap in sorted(rows)))


def _group_of(verdict: RejudgeVerdict) -> str:
    return str(verdict.detail.get("member", ""))


def verdict_part(verdicts: Sequence[RejudgeVerdict]) -> str:
    """一组判定的摘要: 行、判定结果与行版本."""
    return _sha("\n".join(f"{v.row_id}:{v.outcome}:{v.snapshot}" for v in sorted(verdicts, key=lambda v: v.row_id)))


def preview_token(verdicts: Sequence[RejudgeVerdict]) -> str:
    """预估摘要 ``<行摘要>.<组>=<判定摘要>;...``: 前半在执行接口核对 (轻量), 各组判定摘要由任务里现判后核对."""
    groups: dict[str, list[RejudgeVerdict]] = {}
    for v in verdicts:
        groups.setdefault(_group_of(v), []).append(v)
    parts = ";".join(f"{key}={verdict_part(items)}" for key, items in sorted(groups.items()))
    return f"{digest_token([(v.row_id, v.snapshot) for v in verdicts])}.{parts}"


def split_token(token: str) -> tuple[str, dict[str, str]]:
    digest, _, rest = token.partition(".")
    parts = dict(p.split("=", 1) for p in rest.split(";") if "=" in p)
    return digest, parts


async def judge_scope(rejudger: Rejudger, scope: RejudgeScope) -> list[RejudgeVerdict]:
    ids = await rejudger.candidates(scope)
    return await rejudger.judge_all(ids)


def build_preview(
    kind: RejudgeKind, verdicts: Sequence[RejudgeVerdict], *, samples_per: int | None = SAMPLES_PER_OUTCOME
) -> RejudgePreview:
    counts: Counter[str] = Counter({outcome.value: 0 for outcome in RejudgeOutcome})
    samples: dict[str, list[RejudgeSample]] = {}
    reasons: Counter[str] = Counter()
    for v in verdicts:
        counts[v.outcome.value] += 1
        reasons[f"{v.outcome.value}|{v.reason.split(':')[0][:40]}"] += 1
        bucket = samples.setdefault(v.outcome.value, [])
        if samples_per is None or len(bucket) < samples_per:
            bucket.append(RejudgeSample(v.row_id, v.subject, v.reason, dict(v.detail)))
    return RejudgePreview(
        kind=kind,
        total=len(verdicts),
        counts=dict(counts),
        samples=samples,
        frozen_rows=[[v.row_id, v.snapshot, v.outcome.value] for v in verdicts],  # (fork) 冻结范围
        token=preview_token(verdicts),
        reasons=dict(reasons.most_common(30)),
        rescrape_films=len(
            {
                v.metadata_id
                for v in verdicts
                if v.outcome is RejudgeOutcome.NEEDS_RESCRAPE and v.metadata_id is not None
            }
        ),
    )


async def preview(rejudger: Rejudger, scope: RejudgeScope, *, all_samples: bool = False) -> RejudgePreview:
    """只读预估: 不写库. ``all_samples`` 为真时每种结果的样例不设上限 (确认框「展开全部」)."""
    return build_preview(
        rejudger.kind, await judge_scope(rejudger, scope), samples_per=None if all_samples else SAMPLES_PER_OUTCOME
    )


@dataclass
class RejudgeRunResult:
    counts: dict[str, int] = field(default_factory=dict)
    """判定的各结果计数 (含没写库的)."""
    applied: dict[str, int] = field(default_factory=dict)
    """真写库的各结果计数."""
    skipped_changed: int = 0
    held: int = 0  # (fork) 暂停处理而跳过的行
    """判定到落库之间行已被改动而跳过的条数."""
    skipped_ids: list[int] = field(default_factory=list)  # (fork) 冻结范围: 预估后变动而跳过的行 id (有上限)
    skipped_groups: list[str] = field(default_factory=list)
    """组合重审里因现判与预估不同 (含前面几组写库带来的变化) 而整组跳过的子类别 (``group_of`` 的值); 需要重新预估再做."""
    log_ids: list[int] = field(default_factory=list)
    follow_up_task_ids: list[int] = field(default_factory=list)
    rescrape_metadata_ids: list[int] = field(default_factory=list)


@dataclass
class RescrapeNeeds:
    """判成 ``needs_rescrape`` 的影片: 要补抓的站 (没有就是只用快照的按部分重刮) 与已为它们排过补抓的待审行."""

    sites: dict[int, tuple[str, ...]] = field(default_factory=dict)
    probe_reviews: dict[int, list[int]] = field(default_factory=dict)
    """影片 id -> 为它补抓 MGS 的待审行 id: 任务真排出去的影片才给这些行记号."""
    actors: dict[int, None] = field(default_factory=dict)
    """(fork) 要按缓存离线重算的演员 (不联网, 不看 ``rescrape_needed``)."""

    def add(self, verdict: RejudgeVerdict) -> None:
        if verdict.metadata_id is None:
            return
        wanted = tuple(str(site) for site in verdict.detail.get("rescrape_sites", ()))
        # 同一部影片既要补抓站又要只用快照重刮时, 补抓站并进去 (点名的站发请求, 其余仍只读快照).
        self.sites[verdict.metadata_id] = tuple(dict.fromkeys((*self.sites.get(verdict.metadata_id, ()), *wanted)))
        probe = verdict.detail.get("mgs_probe_review")
        if isinstance(probe, int):
            self.probe_reviews.setdefault(verdict.metadata_id, []).append(probe)

    async def submit_actors(self, ctx: RejudgeContext) -> None:
        """(fork) 排只用库里快照的离线演员重算."""
        if not self.actors:
            return
        from ...db.models import TaskType
        from ...handlers.actor_refresh import BACKFILL_PRIORITY
        from ...handlers.models import ActorScrapePayload

        await ctx.repo.create_tasks(
            TaskType.ACTOR_SCRAPE,
            [ActorScrapePayload(actor_id=i, offline=True, no_organize=True) for i in self.actors],
            priority=BACKFILL_PRIORITY,
            group_id=None,
        )

    async def submit(self, ctx: RejudgeContext) -> tuple[list[int], list[int]]:
        """排重刮任务; 返回 (影片 id, 任务 id). 排了补抓 MGS 的待审行同时记一笔, 补抓没拿到时重审不再重复排."""
        ids = list(self.sites)
        payloads = []
        queued: list[int] = []
        for metadata_id in ids:
            payload = await rescrape_payload_for(ctx.repo, metadata_id, only_sites=self.sites[metadata_id])
            if payload is not None:
                payloads.append(payload)
                queued.append(metadata_id)  # 没排成 payload 的 (影片不存在) 不打记号
        task_ids: list[int] = []
        if payloads:
            created = await ctx.repo.submit_scrape_tasks(payloads)
            task_ids = [task.id for task, _ in created if task.id is not None]
            if task_ids:
                await ctx.repo.mark_mgs_probe([r for m in queued for r in self.probe_reviews.get(m, [])])
        return ids, task_ids


async def rescrape_payload_for(
    repo: Repository,
    metadata_id: int,
    only_sites: Sequence[str] = (),
    *,
    fresh: bool = False,
    hint: Mapping[str, Any] | None = None,
) -> Any | None:
    """按部分重刮这部的文本字段 (只用库里已有快照与译文缓存, 不联网请求来源站; 不整理). 影片不存在返回 None.

    ``only_sites`` 非空时只补抓这些站 (它们发请求, 其余站仍只读快照), 且只重做元数据一块 (不动图片).
    ``fresh`` 为真时这些站强制重新请求 (``fresh_sites``: 不借库里旧快照记着的详情页地址), 离线重算「选错片的站」定向重刮用;
    ``hint`` 是离线重算记下的胜出那部片的线索, 点名的站第一次请求就带上."""
    from ...handlers.models import CacheKind, ScrapePart, ScrapePayload

    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        return None
    files = [m for m in await repo.get_media_by_metadata_id(metadata_id) if m.id is not None]
    content_type: ContentType = meta.content_type
    return ScrapePayload(
        number=meta.number,
        content_type=content_type,
        media_file_id=files[0].id if files else None,
        use_cache={CacheKind.metadata, CacheKind.trans},
        variant="" if files else meta.variant,
        no_organize=True,
        parts={ScrapePart.metadata}
        if only_sites
        else {
            ScrapePart.metadata,
            ScrapePart.images,
        },  # (fork) 复核重判字段后连带重选图片 (身份判定会改封面来源); 都按快照, 不请求来源站
        only_sites=list(only_sites),
        fresh_sites=list(only_sites) if fresh else [],
        fresh_hint=dict(hint) if hint and fresh else {},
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
    """执行: 先核对行摘要 (不一致抛 ``ValueError`` 不写任何东西), 再按组 (组合重审的各子类别依次) 现判现写.

    每组落库前重新判定, 与预估时该组的判定摘要不同 (含前面几组写库带来的变化) 就整组跳过计入 ``skipped_changed``
    (只有一组的普通类别直接整体作废). 落库在写锁内逐行核对行版本. 绝不调整理 / NFO 同步.
    """
    current = await rejudger.digest(scope)
    expected: dict[str, str] | None = None
    if expect_token is not None:
        digest, expected = split_token(expect_token)
        if digest_token(current) != digest:
            raise ValueError("预估已过期")
    ids_by_group: dict[str, list[int]] = {}
    for row_id, _snap in current:
        ids_by_group.setdefault(rejudger.group_of(row_id), []).append(row_id)
    result = RejudgeRunResult()
    counter: Counter[str] = Counter()
    applied: Counter[str] = Counter()
    needs = RescrapeNeeds()
    total = len(current)
    done = 0
    for key, group_ids in ids_by_group.items():
        verdicts = await rejudger.judge_all(group_ids)
        if expected is not None and verdict_part(verdicts) != expected.get(key):
            if "" in ids_by_group:  # 普通类别只有一组
                raise ValueError("预估已过期")
            result.skipped_changed += len(group_ids)  # 现判与预估不同: 整组跳过, 重新预估后再做
            result.skipped_groups.append(key)
            done += len(group_ids)
            logger.info("review rejudge group changed, skipped", group=key, rows=len(group_ids))
            continue
        held = await ctx.repo.held_metadata_ids([v.metadata_id for v in verdicts])  # (fork) 暂停处理
        for verdict in verdicts:
            done += 1
            if verdict.metadata_id in held:
                result.held += 1
                continue
            counter[verdict.outcome.value] += 1
            if verdict.outcome in WRITING_OUTCOMES:
                outcome = await rejudger.apply(verdict, ctx)
                if outcome.applied:
                    applied[verdict.outcome.value] += 1
                    result.log_ids.extend(outcome.log_ids)
                else:
                    result.skipped_changed += 1
            elif verdict.outcome is RejudgeOutcome.NEEDS_RESCRAPE and verdict.metadata_id is not None:
                needs.add(verdict)
            elif verdict.outcome is RejudgeOutcome.NEEDS_RESCRAPE and "recheck_actor" in verdict.detail:  # (fork)
                needs.actors[int(verdict.detail["recheck_actor"])] = None
            if on_progress is not None and (done % 20 == 0 or done == total):
                await on_progress(done, total, f"已判 {done}/{total}")
    result.counts = dict(counter)
    result.applied = dict(applied)
    await needs.submit_actors(ctx)  # (fork)
    if rescrape_needed and needs.sites:
        result.rescrape_metadata_ids, result.follow_up_task_ids = await needs.submit(ctx)
    return result
