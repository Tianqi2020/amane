"""(fork) 共演 / 演员资料来源待审的「大模型先判、把握高的进建议批量确认」: 出建议、看清单、一键确认整批 (``handlers/review_suggest.py``)."""

from typing import Annotated

from fastapi import APIRouter, Query, Response

from ...aggregate.review_suggest import SuggestAsker
from ...db.models import ReviewSuggestionKind
from ...handlers.review_suggest import ReviewSuggestService
from ...undo import new_batch
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.review_suggestions import (
    ReviewSuggestionAskResponse,
    ReviewSuggestionBatchConfirmRequest,
    ReviewSuggestionBatchConfirmResponse,
    ReviewSuggestionBatchList,
    ReviewSuggestionItem,
)
from ..support.undo_header import offer_undo
from .facet_dedup_reviews import batch_threshold

router = APIRouter(prefix="/review-suggestions", tags=["review-suggestions"])

ASK_LIMIT = 60
LIST_LIMIT = 200


def _service(repo: RepoDep, config: ConfigDep, asker: SuggestAsker | None) -> ReviewSuggestService:
    return ReviewSuggestService(repo, asker, batch_threshold(config))


@router.post("/{kind}/suggest")
async def ask_review_suggestions(
    kind: ReviewSuggestionKind,
    repo: RepoDep,
    config: ConfigDep,
    runtime: RuntimeDep,
    limit: Annotated[int, Query(ge=1, le=ASK_LIMIT)] = 30,
) -> ReviewSuggestionAskResponse:
    """让大模型对还没有有效建议的待审行出建议 (一次最多 ``limit`` 条; 把握度达到门槛的列进 ``GET /{kind}/batch``). 没配大模型时什么也不做."""
    adjudicator = runtime.current_adjudicator()
    asker = adjudicator if isinstance(adjudicator, SuggestAsker) else None
    result = await _service(repo, config, asker).ask(kind, limit)
    return ReviewSuggestionAskResponse(
        asked=result.asked, suggested=result.suggested, failed=result.failed, unavailable=result.unavailable
    )


@router.get("/{kind}/batch")
async def list_batch_suggestions(
    kind: ReviewSuggestionKind, repo: RepoDep, config: ConfigDep
) -> ReviewSuggestionBatchList:
    """建议批量确认: 大模型对待审行给过结论、把握度达到门槛 (``min(batch_confirm_threshold, min_confidence)``, 与分类重名同一个) 的清单."""
    service = _service(repo, config, None)
    items = list(await service.suggested(kind))
    return ReviewSuggestionBatchList(
        threshold=batch_threshold(config),
        total=sum(1 for i in items if i.applies),
        items=[
            ReviewSuggestionItem(
                ref_id=i.ref_id,
                subject=i.subject,
                choice=i.choice,
                confidence=i.confidence,
                reason=i.reason,
                applies=i.applies,
            )
            # (fork) 会执行的排前面: 一键确认只带清单里列出的, 不能让只能逐条看的占掉名额
            for i in sorted(items, key=lambda i: not i.applies)[:LIST_LIMIT]
        ],
    )


@router.post("/{kind}/batch-confirm")
async def batch_confirm_suggestions(
    kind: ReviewSuggestionKind,
    req: ReviewSuggestionBatchConfirmRequest,
    repo: RepoDep,
    config: ConfigDep,
    response: Response,
) -> ReviewSuggestionBatchConfirmResponse:
    """把清单里的建议按各审核页自己的决定一次执行: 共演 ``adopt`` = 采纳、``reject`` = 撤回 (与逐条同一路径, 不改名单, 重刮才生效);
    演员来源 ``other`` = 确认保留库里现值、``same`` = 确认页面就是这个演员 (与逐条确认同一条路径, 并排一次按缓存的演员刮削). 每条的依据 (理由、把握度) 记在日志与建议行里; 某条失败不影响别的.
    这一次的决定记在同一个修改记录批次 (应答头 ``X-Undo-Batch``), 可整批撤销."""
    batch = new_batch()  # (fork)
    picks = {item.ref_id: item.choice for item in req.items}
    result = await _service(repo, config, None).confirm(kind, picks, batch=batch)
    offer_undo(response, batch, len(result.done))
    return ReviewSuggestionBatchConfirmResponse(done=result.done, failed=result.failed, skipped=result.skipped)
