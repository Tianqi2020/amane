"""(fork) 冻结预估范围的重审执行 (第六批, ``reviews.rejudge_frozen_scope``).

原做法的预估与执行都按「该类全部待审行」取范围并整批核对: 批量刮削在跑时会不断新建待审行, 预估之后哪怕只多出一行整批作废 (409 / ``stale``).
冻结范围的做法:

- 预估时把判过的行 (行 id、行版本、判定结果) 存进 ``review_rejudge_previews`` (保留 24 小时), 返回 ``preview_id``;
- 执行只处理这些行; 预估之后新出现的行不在这次重审里 (它们建行时已按现行规则判过);
- 逐行核对: 现判的行版本与判定结果和预估一致才落库, 不一致只跳过这一行, 计入 ``skipped_changed`` 并列出 id;
- 只有 ``preview_id`` 不存在或已过期才作废 (409). 组合重审 (``unresolved``) 保留按组的顺序, 组内同样按行跳过.

关掉设置 (或请求不带 ``preview_id``) 走原来的整批核对路径 (``service.run``).
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

import structlog

from .protocol import WRITING_OUTCOMES, RejudgeContext, RejudgeOutcome, Rejudger, RejudgeVerdict
from .service import RejudgeRunResult, RescrapeNeeds

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

logger = structlog.get_logger()

SKIPPED_IDS_LIMIT = 2000
"""结果里最多列出多少个被跳过的行 id."""


def freeze_rows(verdicts: Sequence[RejudgeVerdict]) -> list[list[Any]]:
    """预估判过的行: ``[行 id, 行版本, 判定结果]``."""
    return [[v.row_id, v.snapshot, v.outcome.value] for v in verdicts]


def _same(frozen: tuple[str, str], verdict: RejudgeVerdict) -> bool:
    return frozen == (verdict.snapshot, verdict.outcome.value)


async def run_frozen(
    rejudger: Rejudger,
    ctx: RejudgeContext,
    rows: Sequence[Sequence[Any]],
    *,
    rescrape_needed: bool = False,
    on_progress: Callable[[int, int, str], Awaitable[None]] | None = None,
) -> RejudgeRunResult:
    """按冻结的行执行 (见模块说明). 绝不调整理 / NFO 同步."""
    frozen = {int(r[0]): (str(r[1]), str(r[2])) for r in rows}
    ids_by_group: dict[str, list[int]] = {}
    for row_id in sorted(frozen):
        ids_by_group.setdefault(rejudger.group_of(row_id), []).append(row_id)
    result = RejudgeRunResult()
    counter: Counter[str] = Counter()
    applied: Counter[str] = Counter()
    needs = RescrapeNeeds()
    skipped_ids: list[int] = []
    total = len(frozen)
    done = 0
    # (fork) 中断后续做: 本任务上次已经写过的行照已做计, 不再判 (行已变, 否则会算成「期间被改过」)
    written = await ctx.repo.rejudge_done_rows(ctx.task_id) if ctx.task_id is not None else {}
    log_key = getattr(rejudger, "log_key", lambda row_id: (rejudger.kind.value, row_id))
    for group_ids in ids_by_group.values():
        verdicts = {v.row_id: v for v in await rejudger.judge_all([i for i in group_ids if log_key(i) not in written])}
        for row_id in group_ids:
            done += 1
            verdict = verdicts.get(row_id)
            if before := written.get(log_key(row_id)):
                log_id, outcome_value = before
                counter[outcome_value] += 1
                applied[outcome_value] += 1
                result.log_ids.append(log_id)
            elif verdict is None or not _same(frozen[row_id], verdict):
                result.skipped_changed += 1  # 预估之后这一行变了 (或已不在待审): 只跳过它
                skipped_ids.append(row_id)
            else:
                counter[verdict.outcome.value] += 1
                if verdict.outcome in WRITING_OUTCOMES:
                    outcome = await rejudger.apply(verdict, ctx)
                    if outcome.applied:
                        applied[verdict.outcome.value] += 1
                        result.log_ids.extend(outcome.log_ids)
                    else:
                        result.skipped_changed += 1
                        skipped_ids.append(row_id)
                elif verdict.outcome is RejudgeOutcome.NEEDS_RESCRAPE and verdict.metadata_id is not None:
                    needs.add(verdict)
                elif verdict.outcome is RejudgeOutcome.NEEDS_RESCRAPE and "recheck_actor" in verdict.detail:
                    needs.actors[int(verdict.detail["recheck_actor"])] = None
            if on_progress is not None and (done % 20 == 0 or done == total):
                await on_progress(done, total, f"已判 {done}/{total}")
    result.counts = dict(counter)
    result.applied = dict(applied)
    result.skipped_ids = skipped_ids[:SKIPPED_IDS_LIMIT]
    if skipped_ids:
        logger.info("review rejudge rows changed since preview, skipped", rows=len(skipped_ids))
    await needs.submit_actors(ctx)
    if rescrape_needed and needs.sites:
        result.rescrape_metadata_ids, result.follow_up_task_ids = await needs.submit(ctx)
    return result
